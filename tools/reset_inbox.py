"""Ящик Ивана в исходное перед дублем.

Трогает только 10 засеянных писем (по Message-ID из .runtime/seed_mail.json)
и наши ответы на них (по In-Reply-To). Чужие письма ящика не трогает.
"""
from __future__ import annotations

import email
import email.header
import imaplib
import re
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dotenv import dotenv_values  # noqa: E402


def _sent_folder(client) -> str:
    _, rows = client.list()
    for row in rows or ():
        line = row.decode(errors='ignore')
        if '\\Sent' in line:
            return line.rsplit(' ', 1)[-1].strip('"')
    return 'Sent'


# Письма, которые демо само рассылало раньше (приглашения, поручения) — убираем по точным темам.
DEMO_SUBJECTS = ('ИИ-агенты: кто что узнал', 'Открытый вопрос: выбор модели ИИ', 'Поручение и приглашение на встречу по ИИ-агентам',
                 'Приглашение: ИИ-агенты: кто что узнал', 'Приглашение: Открытый вопрос: выбор модели ИИ')


def _demo_subject(subject: str) -> bool:
    bare = re.sub(r'^\s*((re|fwd?|ответ)\s*:\s*)+', '', subject, flags=re.I).strip()
    return bare.startswith(DEMO_SUBJECTS)


def _index(client) -> list[tuple[str, str, str]]:
    """(uid, Message-ID, In-Reply-To) писем за последние дни; HEADER-поиск Яндекс не умеет."""
    _, data = client.uid('search', None, 'SINCE 26-Nov-2026')
    uids = (data[0] or b'').decode().split()
    if not uids:
        return []
    _, rows = client.uid('fetch', ','.join(uids), '(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID IN-REPLY-TO SUBJECT)])')
    out = []
    for row in rows:
        if not isinstance(row, tuple):
            continue
        meta, raw = row[0].decode(errors='ignore'), row[1].decode(errors='ignore')
        uid = meta.split('UID ', 1)[1].split()[0].strip(')')
        msg = email.message_from_string(raw)
        subject = str(email.header.make_header(email.header.decode_header(msg.get('Subject') or '')))
        reply = (msg.get('In-Reply-To') or '').strip()
        out.append((uid, (msg.get('Message-ID') or '').strip(), 'demo' if _demo_subject(subject) else reply))
    return out


def main() -> None:
    config = dotenv_values(ROOT / '.env')
    seeds = [v['message_id'] for v in json.loads((ROOT / '.runtime/seed_mail.json').read_text('utf-8')).values()]
    client = imaplib.IMAP4_SSL('imap.yandex.ru', 993, timeout=30)
    client.login(config['ASSISTANT_SMTP_USER'], config['ASSISTANT_SMTP_PASSWORD'])
    client.select('INBOX')
    seedset = set(seeds) | {'demo'}
    unseen = removed = cleaned = 0
    for uid, mid, reply in _index(client):
        if mid in seedset:
            client.uid('STORE', uid, '-FLAGS', r'(\Seen \Answered)')
            unseen += 1
        elif reply in seedset:
            client.uid('STORE', uid, '+FLAGS', r'(\Deleted)')
            removed += 1
    client.expunge()
    client.select(f'"{_sent_folder(client)}"')
    for uid, _mid, reply in _index(client):
        if reply in seedset:
            client.uid('STORE', uid, '+FLAGS', r'(\Deleted)')
            cleaned += 1
    client.expunge()
    client.logout()
    print(f'входящие: непрочитанных {unseen}/{len(seeds)}, убрано ответов {removed}; отправленные: убрано {cleaned}')


if __name__ == '__main__':
    main()
