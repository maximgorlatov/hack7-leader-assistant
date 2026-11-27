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
CREATE TABLE IF NOT EXISTS caldav_deliveries (artifact TEXT PRIMARY KEY);
'''
ADDRESS = re.compile(r'[^\s@<>;,]+@[^\s@<>;,]+\.[^\s@<>;,]+')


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

    @classmethod
    def from_config(cls, config: dict, *, mailbox: ImapMailbox | None = None) -> MailTransport | None:
        host = config.get('ASSISTANT_SMTP_HOST') or ('smtp.yandex.ru' if mailbox else '')
        if not host:
            return None
        username = config.get('ASSISTANT_SMTP_USER') or (mailbox.user if mailbox else '')
        password = config.get('ASSISTANT_SMTP_PASSWORD') or (mailbox.password if mailbox else '')
        sender = config.get('ASSISTANT_SMTP_FROM') or (username if mailbox else '')
        port = int(config.get('ASSISTANT_SMTP_PORT') or '465')
        recipients = json.loads(config.get('ASSISTANT_SMTP_RECIPIENTS') or '{}')
        raw_allow = config.get('ASSISTANT_MAIL_ALLOW_TO')
        allow_to = (frozenset(value.lstrip('@').casefold()
                              for value in re.split(r'[,;\s]+', raw_allow or '') if value)
                    if raw_allow is not None or mailbox else None)
        if not isinstance(recipients, dict):
            raise ValueError('ASSISTANT_SMTP_RECIPIENTS должен сопоставлять email с email.')
        if allow_to is None and not recipients:
            return None
        if not ADDRESS.fullmatch(sender):
            raise ValueError('Для SMTP укажите отправителя и адреса тестовых получателей.')
        if any(not isinstance(target, str) or not ADDRESS.fullmatch(source) or not ADDRESS.fullmatch(target)
               for source, target in recipients.items()):
            raise ValueError('ASSISTANT_SMTP_RECIPIENTS должен сопоставлять email с email.')
        if not 0 < port < 65536 or bool(username) != bool(password):
            raise ValueError('Проверьте порт, пользователя и пароль SMTP.')
        return cls(host, port, sender, username, password,
                   {source.casefold(): target for source, target in recipients.items()}, allow_to, mailbox)

    def _allowed(self, address: str) -> bool:
        address = address.casefold()
        return bool(ADDRESS.fullmatch(address) and (
            self.allow_to is None or address in self.allow_to or address.rpartition('@')[2] in self.allow_to
        ))

    def _target(self, address: str) -> str | None:
        address = address.casefold()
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
        database = db.execute('PRAGMA database_list').fetchone()[2]
        if not database:
            self._flush(db)
            return
        with Path(database).with_suffix('.smtp.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._flush(db)

    def _flush(self, db: sqlite3.Connection) -> None:
        queue = []
        sent = set(map(tuple, db.execute('SELECT artifact, address FROM smtp_deliveries')))
        rows = db.execute("SELECT key, recipient, content FROM artifacts WHERE folder='outbox' "
                          'AND key NOT IN (SELECT artifact FROM smtp_drafts) ORDER BY rowid').fetchall()
        with db:
            for row in rows:
                key = row['key']
                addresses = self.addresses(row['recipient'])
                if not addresses and self.allow_to is not None:
                    db.execute('INSERT OR IGNORE INTO smtp_drafts VALUES (?)', (key,))
                    continue
                remaining = tuple(address for address in addresses if (key, address) not in sent)
                if self.mailbox and remaining:
                    queue.append((key, addresses, row['content']))
                else:
                    queue.extend((key, (address,), row['content']) for address in remaining)
        if queue:
            parser = BytesParser(policy=policy.SMTP)
            with self.connect() as client:
                for key, addresses, content in queue:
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
                    if self.mailbox:
                        message.replace_header('Message-ID', f'<{artifact_id(key)}@{self.sender.rpartition("@")[2]}>')
                    if message['Cc']:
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
               in_reply_to: str = '', references: str = '', draft: bool = False) -> None:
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
    db.execute('INSERT OR IGNORE INTO artifacts VALUES (?, ?, ?, ?, ?, ?, ?)',
               (key, 'outbox', kind, ', '.join((*recipients, *cc)), message['Subject'], now.isoformat(), message.as_bytes()))
    if draft:
        db.execute('INSERT OR IGNORE INTO smtp_drafts VALUES (?)', (key,))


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
                rsvp: bool = False) -> None:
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
    db.execute('INSERT OR IGNORE INTO artifacts VALUES (?, ?, ?, ?, ?, ?, ?)',
               (key, 'calendar', kind, ', '.join(recipients), title, now.isoformat(), payload))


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
