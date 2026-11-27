"""Ящик Ивана в исходное перед дублем: 10 засеянных писем непрочитаны, ответы прошлых дублей убраны."""
from __future__ import annotations

import imaplib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dotenv import dotenv_values  # noqa: E402

from assistant.demo_seen import _PREFIX, _bare, _headers  # noqa: E402


def _sent_folder(client) -> str:
    _, rows = client.list()
    for row in rows or ():
        line = row.decode(errors='ignore')
        if '\\Sent' in line:
            return line.rsplit(' ', 1)[-1].strip('"')
    return 'Sent'


def main() -> None:
    config = dotenv_values(Path(__file__).resolve().parents[1] / '.env')
    client = imaplib.IMAP4_SSL('imap.yandex.ru', 993, timeout=30)
    client.login(config['ASSISTANT_SMTP_USER'], config['ASSISTANT_SMTP_PASSWORD'])
    client.select('INBOX')
    recent = _headers(client, 'SINCE 27-Nov-2026')
    seeded = {_bare(s) for _, s in recent if not _PREFIX.match(s)}
    removed = unseen = 0
    for uid, subject in recent:
        if _PREFIX.match(subject) or subject.startswith(('Протокол', 'Поручение')):
            client.uid('store', uid, '+FLAGS', '(\\Deleted)')
            removed += 1
        else:
            client.uid('store', uid, '-FLAGS', '(\\Seen \\Answered)')
            unseen += 1
    client.expunge()
    client.select(f'"{_sent_folder(client)}"')
    cleaned = 0
    for uid, subject in _headers(client, 'SINCE 27-Nov-2026'):
        if _bare(subject) in seeded or subject.startswith(('Поручение', 'Протокол')):
            client.uid('store', uid, '+FLAGS', '(\\Deleted)')
            cleaned += 1
    client.expunge()
    client.logout()
    print(f'входящие: непрочитанных {unseen}, убрано ответов {removed}; отправленные: убрано {cleaned}')


if __name__ == '__main__':
    main()
