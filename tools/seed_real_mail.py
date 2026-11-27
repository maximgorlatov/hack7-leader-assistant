from __future__ import annotations

import argparse
import fcntl
import json
import smtplib
import sys
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from assistant.delivery import SEED_MAIL
from assistant.demo_delivery import seed_recipient, seed_senders
from assistant.mail_flow import MailFlow
from assistant.models import Email, read_inbox
from assistant.profile_store import atomic_write
from assistant.service import Service
from assistant.settings import Settings


def select_mail(settings: Settings, limit: int) -> tuple[Email, ...]:
    with TemporaryDirectory(prefix='.mail-seed-', dir=Path.cwd()) as state:
        service = Service(replace(settings, state=Path(state)), settings.dataset_profile)
        service.reset_demo_mail()
        ordered = MailFlow(service, 0, 0).ordered_mail()
        if len(ordered) < limit:
            selected = {mail.id for mail in ordered}
            ordered += tuple(mail for mail in read_inbox(service.dataset / 'inbox.csv') if mail.id not in selected)
        return ordered[:limit]


def seed_mail(emails: tuple[Email, ...], config: dict, path: Path = SEED_MAIL) -> None:
    recipient = seed_recipient(config)
    senders = seed_senders(config)
    if any(sender.sender.casefold() == recipient.casefold() for sender in senders):
        raise ValueError('Используйте ящики отправителей, отличные от ящика Ивана.')
    path.parent.mkdir(parents=True, exist_ok=True)
    routed, clients, manifest = {}, {}, {}
    with path.with_suffix('.lock').open('a') as lock, ExitStack() as stack:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for mail in emails:
            identity = (mail.from_email or mail.from_name).casefold()
            sender = routed.setdefault(identity, senders[len(routed) % len(senders)])
            if sender.sender not in clients:
                clients[sender.sender] = stack.enter_context(sender.connect())
            message = EmailMessage(policy=policy.SMTP)
            message['From'] = Address(display_name=mail.from_name, addr_spec=sender.sender)
            message['To'] = recipient
            message['Subject'] = mail.subject
            message['Date'] = format_datetime(datetime.now(UTC))
            message['Message-ID'] = message_id = make_msgid(domain=sender.sender.rpartition('@')[2])
            message.set_content(mail.body)
            refused = clients[sender.sender].send_message(message, from_addr=sender.sender, to_addrs=[recipient])
            if refused:
                raise smtplib.SMTPRecipientsRefused(refused)
            manifest[mail.id] = {'message_id': message_id, 'address': sender.sender}
            atomic_write(path, (json.dumps(manifest, ensure_ascii=False, indent=2) + '\n').encode())
            print(f'Отправлено {mail.id} · {mail.subject}')


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description='Отправить первые письма из очереди демо на Яндекс Почту Ивана.')
    parser.add_argument('--dry-run', action='store_true', help='Показать выборку без SMTP и записи seed_mail.json.')
    parser.add_argument('--limit', type=int, default=10, help='Число писем в порядке табло (по умолчанию 10).')
    args = parser.parse_args(argv)
    if args.limit < 1:
        parser.error('--limit должен быть положительным.')
    try:
        settings = Settings.load(demo=True)
        emails = select_mail(settings, args.limit)
        if not emails:
            raise ValueError('В очереди демо нет писем.')
        if args.dry_run:
            for mail in emails:
                print(f'{mail.id} · {mail.from_name} · {mail.subject}')
        else:
            seed_mail(emails, settings.dotenv())
    except ValueError as exc:
        parser.exit(1, f'{exc}\n')
    except OSError as exc:
        parser.exit(1, f'Засев прерван ({type(exc).__name__}). Сведения об отправленных письмах в {SEED_MAIL}.\n')


if __name__ == '__main__':
    main()
