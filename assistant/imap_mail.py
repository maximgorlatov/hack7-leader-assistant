from __future__ import annotations

import base64
import hashlib
import imaplib
import re
import ssl
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
from html.parser import HTMLParser

IDS = re.compile(r'<[^\s<>@]+@[^\s<>@]+>')
FETCH_UID = re.compile(rb'\bUID (\d+)\b')
INTERNALDATE = re.compile(rb'INTERNALDATE "([^"]+)"')
SENT = re.compile(rb'^\(([^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL)\s+(.+)$', re.I)
SENT_NAMES = {
    b'sent',
    b'&' + base64.b64encode('Отправленные'.encode('utf-16-be')).rstrip(b'=').replace(b'/', b',') + b'-',
}


class MailboxError(ValueError):
    pass


def _ok(result):
    status, data = result
    if status != 'OK':
        raise MailboxError('IMAP не подтвердил операцию.')
    return data


class _PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        self.hidden += int(tag in ('style', 'script', 'head'))
        if not self.hidden and tag in ('br', 'p', 'div', 'li', 'tr'):
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in ('style', 'script', 'head') and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _address(message, header):
    pairs = getaddresses([str(value) for value in message.get_all(header, ())])
    return next(((name, address) for name, address in pairs if address), ('', ''))


def _mail(payload, received, mailbox, validity, uid):
    from .models import Email

    message = BytesParser(policy=policy.default).parsebytes(payload)
    name, address = _address(message, 'From')
    _, reply_to = _address(message, 'Reply-To')
    identifier = next(iter(IDS.findall(str(message.get('Message-ID', '')))), '')
    refs = IDS.findall(str(message.get('References', '')))
    if not refs:
        refs = IDS.findall(str(message.get('In-Reply-To', '')))
    body = ''
    if part := message.get_body(preferencelist=('plain', 'html')):
        try:
            body = part.get_content(errors='replace')
        except LookupError:
            body = (part.get_payload(decode=True) or b'').decode('utf-8', 'replace')
        if part.get_content_subtype() == 'html':
            parser = _PlainHTML()
            parser.feed(body)
            body = ''.join(parser.parts)
    priority = str(message.get('X-Priority', '')).strip()
    importance = str(message.get('Importance', '')).strip().casefold()
    return Email(
        identifier or f'imap:{mailbox}:{validity}:{uid}', received, name or address, address, '',
        str(message.get('To', '')), str(message.get('Subject', '')), body.strip(), '',
        message_id=identifier, references=' '.join(refs), reply_to=reply_to,
        urgent=priority[:1] in ('1', '2') or importance in ('high', 'urgent'), imap=True,
    )


@dataclass(frozen=True)
class Cursor:
    validity: int
    uid: int
    since: datetime


@dataclass(frozen=True)
class ImapMailbox:
    host: str
    port: int
    user: str
    password: str = field(repr=False)

    @classmethod
    def from_config(cls, config: dict) -> ImapMailbox:
        user = config.get('ASSISTANT_IMAP_USER') or ''
        password = config.get('ASSISTANT_IMAP_PASSWORD') or ''
        port = int(config.get('ASSISTANT_IMAP_PORT') or '993')
        if not user or not password or not 0 < port < 65536:
            raise MailboxError('Укажите пользователя, пароль приложения и корректный порт IMAP.')
        return cls(config.get('ASSISTANT_IMAP_HOST') or 'imap.yandex.ru', port, user, password)

    @property
    def key(self) -> str:
        return hashlib.sha256(f'{self.host.casefold()}:{self.port}:{self.user.casefold()}'.encode()).hexdigest()[:24]

    @contextmanager
    def connect(self):
        try:
            with imaplib.IMAP4_SSL(self.host, self.port, ssl_context=ssl.create_default_context(), timeout=10) as client:
                _ok(client.login(self.user, self.password))
                yield client
        except (OSError, imaplib.IMAP4.error) as exc:
            raise MailboxError('Не удалось выполнить операцию IMAP.') from exc

    @staticmethod
    def _int_response(client, name):
        _, data = client.response(name)
        if not data or not data[-1] or not data[-1].isdigit():
            raise MailboxError(f'IMAP не вернул {name} для INBOX.')
        return int(data[-1])

    def count(self) -> int:
        with self.connect() as client:
            return int(_ok(client.select('INBOX', readonly=True))[0])

    def poll(self, cursor: Cursor | None, now: datetime, through: datetime):
        with self.connect() as client:
            _ok(client.select('INBOX', readonly=True))
            validity = self._int_response(client, 'UIDVALIDITY')
            if cursor is None:
                return [], Cursor(validity, self._int_response(client, 'UIDNEXT') - 1, now)
            last = cursor.uid if cursor.validity == validity else 0
            requested = _ok(client.uid('SEARCH', None, 'UID', f'{last + 1}:*'))
            uids = sorted({int(value) for value in (requested[0] or b'').split() if int(value) > last})
            emails = []
            for uid in uids:
                payload = _ok(client.uid('FETCH', str(uid), '(UID INTERNALDATE BODY.PEEK[])'))
                record = next((part for part in payload if isinstance(part, tuple)), None)
                if record:
                    meta, raw = record
                    received = INTERNALDATE.search(meta)
                    returned = FETCH_UID.search(meta)
                    if not received or not returned or int(returned[1]) != uid:
                        raise MailboxError('IMAP вернул неполное письмо.')
                    received = datetime.strptime(received[1].decode().strip(), '%d-%b-%Y %H:%M:%S %z')
                    if received > through:
                        break
                    if cursor.validity == validity or received >= cursor.since.replace(microsecond=0):
                        emails.append(_mail(raw, received.astimezone(UTC), self.key, validity, uid))
                last = uid
            return emails, Cursor(validity, last, cursor.since)

    def append_sent(self, content: bytes, now: datetime) -> None:
        with self.connect() as client:
            candidates = []
            for entry in _ok(client.list()):
                match = SENT.fullmatch(entry or b'')
                if match:
                    special = b'\\sent' in match[1].lower().split()
                    if special or match[2].strip(b'"') in SENT_NAMES or match[2].strip(b'"').lower() == b'sent':
                        candidates.append((not special, match[2].decode('ascii')))
            if not candidates:
                raise MailboxError('IMAP не объявил папку отправленных писем (\\Sent).')
            _, folder = min(candidates)
            message = BytesParser(policy=policy.default).parsebytes(content, headersonly=True)
            identifier = str(message.get('Message-ID', ''))
            if IDS.fullmatch(identifier):
                _ok(client.select(folder, readonly=True))
                result = _ok(client.uid('SEARCH', None, 'HEADER', 'Message-ID', identifier))
                if result and result[0] and result[0].strip():
                    return
            _ok(client.append(folder, r'\Seen', now, content))
