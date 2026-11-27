"""Демо-ящик Ивана: на что ответили — помечаем прочитанным, свои копии Re: тоже."""
from __future__ import annotations

import email
import imaplib
import logging
import re
from email.header import decode_header, make_header

LOG = logging.getLogger(__name__)
_PREFIX = re.compile(r'^\s*((re|fwd?|ответ)\s*:\s*)+', re.I)


def _subject(raw: bytes) -> str:
    message = email.message_from_bytes(raw)
    try:
        value = str(make_header(decode_header(message.get('Subject', ''))))
    except (UnicodeDecodeError, LookupError):
        value = message.get('Subject', '')
    return ' '.join(value.split())


def _bare(subject: str) -> str:
    return _PREFIX.sub('', subject).strip().casefold()


def _headers(client: imaplib.IMAP4_SSL, query: str) -> list[tuple[bytes, str]]:
    _, data = client.uid('search', None, query)
    uids = (data[0] or b'').split()
    result = []
    for uid in uids[-300:]:
        _, parts = client.uid('fetch', uid, '(BODY.PEEK[HEADER.FIELDS (SUBJECT)])')
        raw = next((part[1] for part in parts if isinstance(part, tuple)), b'')
        result.append((uid, _subject(raw)))
    return result


def mark_answered_seen(config: dict, subject: str) -> int:
    """Письмо, на которое Иван ответил, и копию его ответа во входящих помечает прочитанными."""
    user, password = config.get('ASSISTANT_SMTP_USER'), config.get('ASSISTANT_SMTP_PASSWORD')
    target = _bare(subject)
    if not user or not password or 'yandex' not in user or not target:
        return 0
    marked = 0
    with imaplib.IMAP4_SSL('imap.yandex.ru', 993, timeout=20) as client:
        client.login(user, password)
        client.select('INBOX')
        moved = False
        for uid, current in _headers(client, 'UNSEEN'):
            if _bare(current) != target:
                continue
            if _PREFIX.match(current):
                # Копия ответа Ивана: SMTP не кладёт её в «Отправленные» — переносим туда сами.
                client.uid('copy', uid, 'Sent')
                client.uid('store', uid, '+FLAGS', '(\\Deleted \\Seen)')
                moved = True
            else:
                client.uid('store', uid, '+FLAGS', '(\\Seen \\Answered)')
            marked += 1
        if moved:
            client.expunge()
            client.select('Sent')
            for uid, current in _headers(client, 'UNSEEN'):
                if _bare(current) == target:
                    client.uid('store', uid, '+FLAGS', '(\\Seen)')
    return marked
