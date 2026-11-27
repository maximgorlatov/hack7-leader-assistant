"""Check Yandex connections without sending mail, writing calendar events or moving the IMAP cursor."""
from __future__ import annotations

import argparse
import smtplib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from assistant.caldav_calendar import CalDAVCalendar
from assistant.delivery import MailTransport
from assistant.imap_mail import ImapMailbox
from assistant.settings import Settings


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file', type=Path, default=Path('.env'))
    parser.add_argument('--summary-only', action='store_true', help='Не печатать названия событий календаря.')
    args = parser.parse_args()
    config = Settings(env_file=args.env_file).env()
    failed = False
    mailbox = None
    try:
        mailbox = ImapMailbox.from_config(config)
        print(f'IMAP · писем во входящих: {mailbox.count()}')
    except (ValueError, OSError) as exc:
        failed = True
        print(f'IMAP · ошибка подключения ({type(exc).__name__})')
    try:
        transport = MailTransport.from_config(config, mailbox=mailbox)
        if transport is None:
            raise ValueError
        with transport.connect() as client:
            if client.noop()[0] != 250:
                raise smtplib.SMTPException
        print('SMTP · подключение и вход проверены')
    except (ValueError, OSError, smtplib.SMTPException) as exc:
        failed = True
        print(f'SMTP · ошибка подключения ({type(exc).__name__})')
    try:
        calendar = CalDAVCalendar.from_config(config)
        zone = ZoneInfo('Europe/Moscow')
        now = datetime.now(UTC)
        events = ()
        for days in (1, 7, 30, 90, 365):
            events = tuple(event for event in calendar.events(now, now + timedelta(days=days), zone)
                           if event.start >= now)[:3]
            if len(events) == 3:
                break
        print(f'CalDAV · ближайшие события (МСК), найдено: {len(events)}')
        if not args.summary_only:
            for event in events:
                print(f'  {event.start:%d.%m.%Y %H:%M} · {event.title}')
    except (ValueError, OSError) as exc:
        failed = True
        print(f'CalDAV · ошибка подключения ({type(exc).__name__})')
    raise SystemExit(int(failed))


if __name__ == '__main__':
    main()
