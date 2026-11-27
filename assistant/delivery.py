from __future__ import annotations

import fcntl
import hashlib
import json
import re
import smtplib
import sqlite3
import ssl
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, getaddresses
from pathlib import Path

from .imap_mail import IDS, ImapMailbox
from .profile_store import atomic_write

SCHEMA = '''
CREATE TABLE IF NOT EXISTS artifacts (
    key TEXT PRIMARY KEY,
    folder TEXT NOT NULL,
    kind TEXT NOT NULL,
    recipient TEXT NOT NULL,
    subject TEXT NOT NULL,
    created TEXT NOT NULL,
    content BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS retired_mail_artifacts (key TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS smtp_deliveries (
    artifact TEXT NOT NULL, address TEXT NOT NULL, PRIMARY KEY (artifact, address)
);
CREATE TABLE IF NOT EXISTS smtp_sent_copies (
    artifact TEXT PRIMARY KEY, content BLOB NOT NULL, appended INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS smtp_drafts (artifact TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS smtp_seed_replies (artifact TEXT PRIMARY KEY, address TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS smtp_calendar_invites (artifact TEXT PRIMARY KEY, sent INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS caldav_deliveries (artifact TEXT PRIMARY KEY);
'''
ADDRESS = re.compile(r'[^\s@<>;,]+@[^\s@<>;,]+\.[^\s@<>;,]+')
SEED_MAIL = Path('.runtime/seed_mail.json')


def demo_mail_routing(config: dict) -> bool:
    return bool(config.get('ASSISTANT_SEED_TO') or config.get('ASSISTANT_SMTP_FALLBACK_TO') is not None)


def seeded_reply(source_id: str) -> tuple[str, str] | None:
    try:
        entry = json.loads(SEED_MAIL.read_text(encoding='utf-8'))[source_id]
        address, message_id = entry['address'], entry['message_id']
        if ADDRESS.fullmatch(address) and IDS.fullmatch(message_id):
            return address, message_id
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


@contextmanager
def delivery_lock(db: sqlite3.Connection, suffix: str):
    database = db.execute('PRAGMA database_list').fetchone()[2]
    if not database:
        yield
        return
    with Path(database).with_suffix(suffix).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@dataclass(frozen=True)
class MailTransport:
    host: str
    port: int
    sender: str
    username: str
    password: str = field(repr=False)
    recipients: dict[str, str]
    allow_to: frozenset[str] | None = None
    mailbox: ImapMailbox | None = None
    demo_routing: bool = False
    fallback_to: str = ''

    @classmethod
    def from_config(cls, config: dict, *, mailbox: ImapMailbox | None = None,
                    demo: bool = False) -> MailTransport | None:
        host = config.get('ASSISTANT_SMTP_HOST') or ('smtp.yandex.ru' if mailbox else '')
        if not host:
            return None
        username = config.get('ASSISTANT_SMTP_USER') or (mailbox.user if mailbox else '')
        password = config.get('ASSISTANT_SMTP_PASSWORD') or (mailbox.password if mailbox else '')
        sender = config.get('ASSISTANT_SMTP_FROM') or (username if mailbox else '')
        port = int(config.get('ASSISTANT_SMTP_PORT') or '465')
        recipients = json.loads(config.get('ASSISTANT_SMTP_RECIPIENTS') or '{}')
        demo_routing = demo and demo_mail_routing(config)
        fallback_to = (config.get('ASSISTANT_SMTP_FALLBACK_TO') or '') if demo_routing else ''
        raw_allow = config.get('ASSISTANT_MAIL_ALLOW_TO')
        allow_to = (frozenset(value.lstrip('@').casefold()
                              for value in re.split(r'[,;\s]+', raw_allow or '') if value)
                    if not demo_routing and (raw_allow is not None or mailbox) else None)
        if not isinstance(recipients, dict):
            raise ValueError('ASSISTANT_SMTP_RECIPIENTS должен сопоставлять email с email.')
        if allow_to is None and not recipients and not demo_routing:
            return None
        if not ADDRESS.fullmatch(sender):
            raise ValueError('Для SMTP укажите отправителя и адреса тестовых получателей.')
        if any(not isinstance(target, str) or not ADDRESS.fullmatch(source) or not ADDRESS.fullmatch(target)
               for source, target in recipients.items()):
            raise ValueError('ASSISTANT_SMTP_RECIPIENTS должен сопоставлять email с email.')
        if fallback_to and not ADDRESS.fullmatch(fallback_to):
            raise ValueError('ASSISTANT_SMTP_FALLBACK_TO должен содержать один email.')
        if not 0 < port < 65536 or bool(username) != bool(password):
            raise ValueError('Проверьте порт, пользователя и пароль SMTP.')
        return cls(host, port, sender, username, password,
                   {source.casefold(): target for source, target in recipients.items()}, allow_to, mailbox,
                   demo_routing, fallback_to)

    def _allowed(self, address: str) -> bool:
        address = address.casefold()
        return bool(ADDRESS.fullmatch(address) and (
            self.allow_to is None or address in self.allow_to or address.rpartition('@')[2] in self.allow_to
        ))

    def _target(self, address: str) -> str | None:
        address = address.casefold()
        if self.demo_routing:
            return self.recipients.get(address, self.fallback_to) if ADDRESS.fullmatch(address) else None
        return self.recipients.get(address, address if self.allow_to is not None else None)

    def addresses(self, recipients: str) -> tuple[str, ...]:
        source = [address for _, address in getaddresses([recipients])]
        addresses = [self._target(address) for address in source]
        if self.allow_to is not None and any(not address or not self._allowed(address) for address in addresses):
            return ()
        return tuple(dict.fromkeys(address for address in addresses if address))

    @contextmanager
    def connect(self):
        context = ssl.create_default_context()
        options = {'host': self.host, 'port': self.port, 'timeout': 10}
        client = (smtplib.SMTP_SSL(**options, context=context) if self.port == 465 else smtplib.SMTP(**options))
        with client:
            if self.port != 465:
                client.starttls(context=context)
            if self.username:
                client.login(self.username, self.password)
            yield client

    def flush(self, db: sqlite3.Connection) -> None:
        with delivery_lock(db, '.smtp.lock'):
            self._flush(db)

    def _flush(self, db: sqlite3.Connection) -> None:
        queue = []
        parser = BytesParser(policy=policy.SMTP)
        sent = set(map(tuple, db.execute('SELECT artifact, address FROM smtp_deliveries')))
        rows = db.execute("SELECT a.key, a.recipient, a.content, s.address AS seeded FROM artifacts a "
                          'LEFT JOIN smtp_seed_replies s ON s.artifact=a.key '
                          "WHERE a.folder='outbox' AND a.key NOT IN (SELECT artifact FROM smtp_drafts) "
                          'ORDER BY a.rowid').fetchall()
        with db:
            for row in rows:
                key = row['key']
                headers = None
                if self.demo_routing:
                    message = parser.parsebytes(row['content'])
                    to = ((self.recipients.get(row['seeded'].casefold(), row['seeded']),) if row['seeded']
                          else self.addresses(str(message['To'] or '')))
                    primary = {address.casefold() for address in to}
                    cc = tuple(address for address in self.addresses(str(message['Cc'] or ''))
                               if address.casefold() not in primary)
                    headers = (to, cc)
                    addresses = (*to, *cc)
                elif row['seeded']:
                    continue
                else:
                    addresses = self.addresses(row['recipient'])
                if not addresses and self.allow_to is not None:
                    db.execute('INSERT OR IGNORE INTO smtp_drafts VALUES (?)', (key,))
                    continue
                remaining = tuple(address for address in addresses if (key, address) not in sent)
                if self.mailbox and remaining:
                    queue.append((key, addresses, row['content'], headers))
                else:
                    queue.extend((key, (address,), row['content'], headers) for address in remaining)
        if queue:
            with self.connect() as client:
                for key, addresses, content, headers in queue:
                    delivered = {row[0] for row in db.execute(
                        'SELECT address FROM smtp_deliveries WHERE artifact=?', (key,),
                    )}
                    pending = [address for address in addresses if address not in delivered]
                    if not pending or not db.execute(
                        'SELECT 1 FROM artifacts WHERE key=? AND key NOT IN (SELECT artifact FROM smtp_drafts)', (key,),
                    ).fetchone():
                        continue
                    message = parser.parsebytes(content)
                    message.replace_header('From', self.sender)
                    if self.mailbox or self.demo_routing:
                        identity = f'{key}:{message["In-Reply-To"] or message["Date"]}' if self.demo_routing else key
                        message.replace_header('Message-ID',
                                               f'<{artifact_id(identity)}@{self.sender.rpartition("@")[2]}>')
                    if headers is not None:
                        for header, targets in zip(('To', 'Cc'), headers, strict=True):
                            del message[header]
                            if targets:
                                message[header] = ', '.join(targets)
                    elif message['Cc']:
                        for header in ('To', 'Cc'):
                            mapped = tuple(dict.fromkeys(
                                target for _, source in getaddresses([message[header] or ''])
                                if (target := self._target(source))
                            ))
                            del message[header]
                            if mapped:
                                message[header] = ', '.join(mapped)
                    else:
                        message.replace_header('To', ', '.join(addresses))
                    refused = client.send_message(message, from_addr=self.sender, to_addrs=pending) or {}
                    with db:
                        db.executemany('INSERT INTO smtp_deliveries VALUES (?, ?)',
                                       ((key, address) for address in pending if address not in refused))
                        if self.mailbox and not refused:
                            db.execute('INSERT OR IGNORE INTO smtp_sent_copies VALUES (?, ?, 0)',
                                       (key, message.as_bytes()))
        if self.mailbox:
            self._append_sent(db)

    def _append_sent(self, db: sqlite3.Connection) -> None:
        pending = db.execute('SELECT artifact, content FROM smtp_sent_copies WHERE appended=0').fetchall()
        for key, content in pending:
            self.mailbox.append_sent(content, datetime.now(UTC))
            with db:
                db.execute('UPDATE smtp_sent_copies SET appended=1 WHERE artifact=?', (key,))


def queue_mail(db: sqlite3.Connection, key: str, kind: str, recipients: tuple[str, ...],
               subject: str, text: str, now: datetime, *, cc: tuple[str, ...] = (),
               in_reply_to: str = '', references: str = '', draft: bool = False) -> bool:
    message = EmailMessage(policy=policy.SMTP)
    message['From'] = 'ИИ-помощник <assistant@outlook.invalid>'
    message['To'] = ', '.join(recipients)
    if cc:
        message['Cc'] = ', '.join(cc)
    message['Subject'] = ' '.join(subject.split())
    message['Date'] = format_datetime(now)
    message['Message-ID'] = f'<{artifact_id(key)}@outlook.invalid>'
    if IDS.fullmatch(in_reply_to):
        message['In-Reply-To'] = in_reply_to
        chain = [value for value in dict.fromkeys(IDS.findall(references)) if value != in_reply_to]
        message['References'] = ' '.join((*chain, in_reply_to))
    if draft:
        message['X-Unsent'] = '1'
    message.set_content(text)
    row = db.execute('INSERT OR IGNORE INTO artifacts VALUES (?, ?, ?, ?, ?, ?, ?)',
                     (key, 'outbox', kind, ', '.join((*recipients, *cc)), message['Subject'],
                      now.isoformat(), message.as_bytes()))
    if draft:
        db.execute('INSERT OR IGNORE INTO smtp_drafts VALUES (?)', (key,))
    return bool(row.rowcount)


def artifact_id(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:24]


def _ical_text(text: str) -> str:
    return (text.replace('\\', '\\\\').replace('\n', '\\n').replace('\r', '')
            .replace(';', '\\;').replace(',', '\\,'))


def _fold(line: str) -> str:
    parts = []
    part = ''
    size = 0
    for char in line:
        width = len(char.encode('utf-8'))
        if size + width > 75:
            parts.append(part)
            part, size = ' ', 1
        part += char
        size += width
    return '\r\n'.join([*parts, part])


def queue_event(db: sqlite3.Connection, key: str, title: str, start: datetime, end: datetime,
                now: datetime, kind: str, recipients: tuple[str, ...] = (), *, category: str = '',
                rsvp: bool = False, invite: bool = False) -> None:
    def instant(value: datetime) -> str:
        return value.astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')

    attendee = 'ATTENDEE;RSVP=TRUE' if rsvp else 'ATTENDEE'
    fields = ['BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//Kuznitsa//Leader Assistant//RU',
              'BEGIN:VEVENT', f'UID:{artifact_id(key)}@calendar.invalid', f'DTSTAMP:{instant(now)}',
              f'DTSTART:{instant(start)}', f'DTEND:{instant(end)}', f'SUMMARY:{_ical_text(title)}',
              'TRANSP:OPAQUE',
              *([f'CATEGORIES:{_ical_text(category)}'] if category else []),
              *[f'{attendee}:mailto:{address}' for address in recipients], 'END:VEVENT', 'END:VCALENDAR']
    payload = ('\r\n'.join(map(_fold, fields)) + '\r\n').encode()
    row = db.execute('INSERT OR IGNORE INTO artifacts VALUES (?, ?, ?, ?, ?, ?, ?)',
                     (key, 'calendar', kind, ', '.join(recipients), title, now.isoformat(), payload))
    if invite and row.rowcount:
        db.execute('INSERT INTO smtp_calendar_invites (artifact) VALUES (?)', (key,))


def materialize(db: sqlite3.Connection, directory: Path) -> None:
    """Publish artifacts and the Outlook journal from the current SQLite queue."""
    with db:
        db.execute('BEGIN IMMEDIATE')
        for (key,) in db.execute('SELECT key FROM retired_mail_artifacts'):
            (directory / 'outbox' / f'{artifact_id(key)}.eml').unlink(missing_ok=True)
        db.execute('DELETE FROM retired_mail_artifacts')
        journal = []
        for row in db.execute('SELECT * FROM artifacts ORDER BY rowid'):
            extension = 'eml' if row['folder'] == 'outbox' else 'ics'
            path = directory / row['folder'] / f'{artifact_id(row["key"])}.{extension}'
            if not path.is_file() or (row['kind'] == 'mail_delegated' and path.read_bytes() != row['content']):
                atomic_write(path, row['content'])
            if extension == 'eml':
                journal.append(json.dumps({
                    'file': path.name, 'kind': row['kind'], 'to': row['recipient'],
                    'subject': row['subject'], 'at': row['created'],
                }, ensure_ascii=False))
        path = directory / 'outbox' / 'journal.jsonl'
        if journal:
            payload = ('\n'.join(journal) + '\n').encode()
            if not path.is_file() or path.read_bytes() != payload:
                atomic_write(path, payload)
        else:
            path.unlink(missing_ok=True)
