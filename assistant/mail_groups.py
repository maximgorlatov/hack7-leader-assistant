from __future__ import annotations

from unicodedata import normalize

from .models import Email


def mail_key(email: Email) -> tuple[str, str, str]:
    if email.imap:
        return '', '', email.id
    sender = email.from_email.strip().casefold() or ' '.join(email.from_name.casefold().split()) or email.id
    subject = ' '.join(normalize('NFC', email.subject).split())
    body = ' '.join(normalize('NFC', email.body).split())
    return sender, subject, body


def copies_label(count: int) -> str:
    if count < 2:
        return ''
    if count % 10 == 1 and count % 100 != 11:
        return f' ({count} одинаковое письмо)'
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return f' ({count} одинаковых письма)'
    return f' ({count} одинаковых писем)'
