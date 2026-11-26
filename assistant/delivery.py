from __future__ import annotations

import hashlib
import json
import re
import smtplib
import sqlite3
import ssl
from dataclasses import dataclass
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, getaddresses
from pathlib import Path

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
'''
ADDRESS = re.compile(r'[^\s@<>;,]+@[^\s@<>;,]+\.[^\s@<>;,]+')


@dataclass(frozen=True)
class MailTransport:
    host: str
    port: int
    sender: str
    username: str
    password: str
    recipients: dict[str, str]

    @classmethod
    def from_config(cls, config: dict) -> MailTransport | None:
        if not (host := config.get('ASSISTANT_SMTP_HOST')):
            return None
        sender = config.get('ASSISTANT_SMTP_FROM') or ''
        port = int(config.get('ASSISTANT_SMTP_PORT') or '465')
        recipients = json.loads(config.get('ASSISTANT_SMTP_RECIPIENTS') or '{}')
        if not ADDRESS.fullmatch(sender) or not isinstance(recipients, dict) or not recipients:
            raise ValueError('Для SMTP укажите отправителя и адреса тестовых получателей.')
        if any(not isinstance(target, str) or not ADDRESS.fullmatch(source) or not ADDRESS.fullmatch(target)
               for source, target in recipients.items()):
            raise ValueError('ASSISTANT_SMTP_RECIPIENTS должен сопоставлять email с email.')
        username, password = (config.get(key) or '' for key in ('ASSISTANT_SMTP_USER', 'ASSISTANT_SMTP_PASSWORD'))
        if not 0 < port < 65536 or bool(username) != bool(password):
            raise ValueError('Проверьте порт, пользователя и пароль SMTP.')
        return cls(host, port, sender, username, password,
                   {source.casefold(): target for source, target in recipients.items()})

    def flush(self, db: sqlite3.Connection) -> None:
        queue = []
        sent = set(map(tuple, db.execute('SELECT artifact, address FROM smtp_deliveries')))
        for row in db.execute("SELECT key, recipient, content FROM artifacts WHERE folder='outbox' ORDER BY rowid"):
            addresses = tuple(dict.fromkeys(self.recipients[address.casefold()]
                                            for _, address in getaddresses([row['recipient']])
                                            if address.casefold() in self.recipients))
            for address in addresses:
                if (row['key'], address) not in sent:
                    queue.append((row['key'], address, row['content']))
        if not queue:
            return
        context = ssl.create_default_context()
        options = {'host': self.host, 'port': self.port, 'timeout': 10}
        client = (smtplib.SMTP_SSL(**options, context=context) if self.port == 465 else smtplib.SMTP(**options))
        with client:
            if self.port != 465:
                client.starttls(context=context)
            if self.username:
                client.login(self.username, self.password)
            parser = BytesParser(policy=policy.SMTP)
            for key, address, content in queue:
                message = parser.parsebytes(content)
                message.replace_header('From', self.sender)
                message.replace_header('To', address)
                client.send_message(message, from_addr=self.sender, to_addrs=[address])
                with db:
                    db.execute('INSERT OR IGNORE INTO smtp_deliveries VALUES (?, ?)', (key, address))


def queue_mail(db: sqlite3.Connection, key: str, kind: str, recipients: tuple[str, ...],
               subject: str, text: str, now: datetime) -> None:
    message = EmailMessage(policy=policy.SMTP)
    message['From'] = 'ИИ-помощник <assistant@outlook.invalid>'
    message['To'] = ', '.join(recipients)
    message['Subject'] = ' '.join(subject.split())
    message['Date'] = format_datetime(now)
    message['Message-ID'] = f'<{artifact_id(key)}@outlook.invalid>'
    message.set_content(text)
    db.execute('INSERT OR IGNORE INTO artifacts VALUES (?, ?, ?, ?, ?, ?, ?)',
               (key, 'outbox', kind, message['To'], message['Subject'], now.isoformat(), message.as_bytes()))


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
                now: datetime, kind: str, recipients: tuple[str, ...] = ()) -> None:
    def instant(value: datetime) -> str:
        return value.astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')

    fields = ['BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//Kuznitsa//Leader Assistant//RU',
              'BEGIN:VEVENT', f'UID:{artifact_id(key)}@calendar.invalid', f'DTSTAMP:{instant(now)}',
              f'DTSTART:{instant(start)}', f'DTEND:{instant(end)}', f'SUMMARY:{_ical_text(title)}',
              'TRANSP:OPAQUE',
              *[f'ATTENDEE:mailto:{address}' for address in recipients], 'END:VEVENT', 'END:VCALENDAR']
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
        if journal:
            path = directory / 'outbox' / 'journal.jsonl'
            payload = ('\n'.join(journal) + '\n').encode()
            if not path.is_file() or path.read_bytes() != payload:
                atomic_write(path, payload)
