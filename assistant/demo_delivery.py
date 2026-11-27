from __future__ import annotations

import json
import re
import sqlite3
import smtplib
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime
from zoneinfo import ZoneInfo

from .delivery import ADDRESS, MailTransport, _fold, artifact_id, delivery_lock

MOSCOW = ZoneInfo('Europe/Moscow')
# Moscow has stayed on UTC+3 since 26 October 2014.
MOSCOW_VTIMEZONE = (
    'BEGIN:VTIMEZONE', 'TZID:Europe/Moscow', 'BEGIN:STANDARD', 'DTSTART:20141026T010000',
    'TZOFFSETFROM:+0400', 'TZOFFSETTO:+0300', 'TZNAME:MSK', 'END:STANDARD', 'END:VTIMEZONE',
)


def seed_senders(config: dict) -> tuple[MailTransport, ...]:
    try:
        accounts = json.loads(config.get('ASSISTANT_SEED_SENDERS') or '[]')
        if not isinstance(accounts, list) or not accounts:
            raise ValueError
        senders = {}
        for account in accounts:
            address, password = account['email'], account['password']
            if (not ADDRESS.fullmatch(address) or not isinstance(password, str) or not password
                    or address.casefold() in senders):
                raise ValueError
            senders[address.casefold()] = MailTransport(account.get('host') or 'smtp.yandex.ru', int(account.get('port') or 465), address, address, password, {})
        return tuple(senders.values())
    except (ValueError, TypeError, KeyError):
        raise ValueError('ASSISTANT_SEED_SENDERS: укажите JSON-список уникальных email и паролей приложений.') from None


def seed_recipient(config: dict) -> str:
    recipient = config.get('ASSISTANT_SEED_TO') or ''
    if not ADDRESS.fullmatch(recipient):
        raise ValueError('ASSISTANT_SEED_TO должен содержать email Ивана.')
    return recipient


def _invitation(key: str, subject: str, content: bytes, organizer: str, attendee: str) -> EmailMessage:
    lines = re.sub(r'\r\n[ \t]', '', content.decode()).split('\r\n')
    fields = []
    for line in lines:
        name, _, value = line.partition(':')
        if name.partition(';')[0] == 'ATTENDEE':
            continue
        if line == 'BEGIN:VEVENT':
            fields.extend(('METHOD:REQUEST', *MOSCOW_VTIMEZONE, line, 'SEQUENCE:0', 'STATUS:CONFIRMED',
                           f'ORGANIZER:mailto:{organizer}', f'ATTENDEE;RSVP=TRUE:mailto:{attendee}'))
        elif name in ('DTSTART', 'DTEND'):
            instant = datetime.strptime(value, '%Y%m%dT%H%M%SZ').replace(tzinfo=UTC).astimezone(MOSCOW)
            fields.append(f'{name};TZID=Europe/Moscow:{instant:%Y%m%dT%H%M%S}')
        else:
            fields.append(line)
    payload = '\r\n'.join(map(_fold, fields)).encode()
    message = EmailMessage(policy=policy.SMTP)
    message['From'] = organizer
    message['To'] = attendee
    message['Subject'] = ' '.join(subject.split())
    message['Date'] = format_datetime(datetime.now(UTC))
    message['Message-ID'] = f'<invite-{artifact_id(key)}@{organizer.rpartition("@")[2]}>'
    message.set_content(f'Приглашение в календарь: {message["Subject"]}')
    message.add_alternative(payload, maintype='text', subtype='calendar', disposition='inline', filename='invite.ics',
                            params={'charset': 'utf-8', 'method': 'REQUEST'})
    return message


def flush_invites(db: sqlite3.Connection, config: dict) -> None:
    with delivery_lock(db, '.calendar-invite.lock'):
        rows = db.execute('SELECT a.key, a.subject, a.content FROM smtp_calendar_invites i '
                          'JOIN artifacts a ON a.key=i.artifact WHERE i.sent=0 ORDER BY a.rowid').fetchall()
        if not rows:
            return
        attendee = seed_recipient(config)
        organizer = config['ASSISTANT_INVITE_FROM'].casefold()
        sender = next((account for account in seed_senders(config) if account.sender.casefold() == organizer), None)
        if sender is None or organizer == attendee.casefold():
            raise ValueError('ASSISTANT_INVITE_FROM должен совпадать с ящиком из ASSISTANT_SEED_SENDERS и отличаться от ящика Ивана.')
        with sender.connect() as client:
            for key, subject, content in rows:
                message = _invitation(key, subject, content, sender.sender, attendee)
                refused = client.send_message(message, from_addr=sender.sender, to_addrs=[attendee])
                if refused:
                    raise smtplib.SMTPRecipientsRefused(refused)
                with db:
                    db.execute('UPDATE smtp_calendar_invites SET sent=1 WHERE artifact=?', (key,))
