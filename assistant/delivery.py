from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime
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
'''
ADDRESS = re.compile(r'[^\s@<>;,]+@[^\s@<>;,]+\.[^\s@<>;,]+')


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
