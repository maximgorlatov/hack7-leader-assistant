from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime
from html import escape

import httpx
import pytest

import check_yandex
from assistant.caldav_calendar import CalDAVCalendar
from assistant.delivery import MailTransport, queue_mail
from assistant.imap_mail import ImapMailbox, MailboxError
from assistant.service import Service

from test_leader_day import config

START = datetime(2026, 12, 8, 8, tzinfo=UTC)
FAKE_ENV = {
    'ASSISTANT_MAIL_SOURCE': 'imap',
    'ASSISTANT_IMAP_USER': 'boss@example.org',
    'ASSISTANT_IMAP_PASSWORD': 'fixture',
    'ASSISTANT_MAIL_ALLOW_TO': 'allowed@example.org, @staff.example',
    'ASSISTANT_CALENDAR_SOURCE': 'caldav',
    'ASSISTANT_CALDAV_USER': 'boss@example.org',
    'ASSISTANT_CALDAV_PASSWORD': 'fixture',
}


def yandex_config(config, **overrides):
    config.env_file.write_text('\n'.join([config.env_file.read_text(),
                                        *(f'{key}={value}' for key, value in (FAKE_ENV | overrides).items())]))
    return replace(config, mail_source='imap', calendar_source='caldav')


def incoming(message_id, *, address='allowed@example.org', subject='Согласование отпуска'):
    message = EmailMessage(policy=policy.SMTP)
    message['From'] = 'Мария Иванова <author@example.org>'
    message['Reply-To'] = address
    message['To'] = 'boss@example.org'
    if message_id:
        message['Message-ID'] = message_id
    message['References'] = '<first@example.org> <previous@example.org>'
    message['Date'] = format_datetime(START - timedelta(days=1))
    message['Subject'] = subject
    message.set_content('Согласуйте отпуск в заявке.')
    message.add_alternative('<p>Согласуйте отпуск в заявке.</p>', subtype='html')
    return message.as_bytes()


class FakeIMAP:
    def __init__(self):
        self.messages = {}
        self.validity = 1
        self.fetches = []
        self.sent = []
        self.append_fail = False

    def __call__(self, host, port, *, ssl_context, timeout):
        assert (host, port) == ('imap.yandex.ru', 993)
        assert ssl_context.check_hostname and timeout == 10
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def login(self, user, password):
        assert (user, password) == ('boss@example.org', 'fixture')
        return 'OK', []

    def select(self, mailbox, *, readonly):
        assert readonly and mailbox in ('INBOX', '"Sent"')
        return 'OK', [str(len(self.messages) if mailbox == 'INBOX' else len(self.sent)).encode()]

    def response(self, field):
        value = self.validity if field == 'UIDVALIDITY' else max(self.messages, default=0) + 1
        return field, [str(value).encode()]

    def uid(self, command, *params):
        if command == 'SEARCH':
            if params[:3] == (None, 'HEADER', 'Message-ID'):
                return 'OK', [b'1' if any(msg['Message-ID'] == params[3] for msg in self.sent) else b'']
            assert params[:2] == (None, 'UID')
            lower = int(params[-1].split(':')[0])
            result = [uid for uid in self.messages if uid >= lower] or sorted(self.messages)[-1:]
            return 'OK', [' '.join(map(str, result)).encode()]
        assert command == 'FETCH'
        uid, fields = params
        assert fields == '(UID INTERNALDATE BODY.PEEK[])'
        self.fetches.append(int(uid))
        received, content = self.messages[int(uid)]
        return 'OK', [(f'1 (UID {uid} INTERNALDATE "{received:%d-%b-%Y %H:%M:%S %z}"'.encode(), content), b')']

    def list(self):
        return 'OK', [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren \\Sent) "/" "Sent"']

    def append(self, mailbox, flags, when, content):
        assert (mailbox, flags) == ('"Sent"', r'\Seen')
        if self.append_fail:
            self.append_fail = False
            return 'NO', [b'fixture failure']
        self.sent.append(BytesParser(policy=policy.SMTP).parsebytes(content))
        return 'OK', [b'APPEND completed']


class FakeSMTP:
    def __init__(self):
        self.sent = []

    def __call__(self, host, port, *, timeout, context):
        assert (host, port) == ('smtp.yandex.ru', 465)
        assert context.check_hostname and timeout == 10
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def login(self, user, password):
        assert (user, password) == ('boss@example.org', 'fixture')

    def send_message(self, message, *, from_addr, to_addrs):
        assert from_addr == 'boss@example.org'
        self.sent.append((message, to_addrs))

    def noop(self):
        return 250, b'OK'


@pytest.fixture
def mailbox(monkeypatch):
    imap, smtp = FakeIMAP(), FakeSMTP()
    monkeypatch.setattr('assistant.imap_mail.imaplib.IMAP4_SSL', imap)
    monkeypatch.setattr('assistant.delivery.smtplib.SMTP_SSL', smtp)
    return imap, smtp


def test_imap_baseline_dedup_and_threaded_smtp_with_sent_retry(config, mailbox):
    imap, smtp = mailbox
    config = yandex_config(config)
    now = START
    service = Service(config, 'p01', clock=lambda: now)
    imap.messages[4] = (START - timedelta(days=2), incoming('<old@example.org>'))
    assert service.ingest() == 0
    assert imap.fetches == []
    now += timedelta(minutes=1)
    imap.messages[5] = (now, incoming('<new@example.org>'))
    imap.messages[6] = (now, incoming('<new@example.org>'))
    imap.messages[7] = (now, incoming('<same-body@example.org>'))
    imap.messages[8] = (now, incoming('<blocked@example.org>', address='staff.example@outsider.example'))
    assert service.ingest() == 3
    assert service.ingest() == 0
    assert imap.fetches == [5, 6, 7, 8]

    actions = service.telegram_mail_actions()
    assert len(actions) == 3
    first, second, blocked = [service.mail_card(item) for item, *_ in actions]
    assert first.mail.received == now
    assert first.mail.from_name == 'Мария Иванова'
    assert first.mail.reply_address == 'allowed@example.org'
    assert first.mail.body == 'Согласуйте отпуск в заявке.'
    assert service._reply_is_draft(blocked.mail)
    service.finish_mail_card(first.item, 1)
    service.finish_mail_card(second.item, 1, skip=True)
    assert service.finish_mail_card(blocked.item, 1).response.draft
    transport = service.mail_transport()
    imap.append_fail = True
    with pytest.raises(MailboxError):
        service.flush_mail(transport)
    assert len(smtp.sent) == 1 and not imap.sent
    service.flush_mail(transport)
    service.flush_mail(transport)
    with service.database() as db, db:
        db.execute('UPDATE smtp_sent_copies SET appended=0')
    service.flush_mail(transport)
    (message, addresses), = smtp.sent
    assert addresses == ['allowed@example.org']
    assert message['In-Reply-To'] == '<new@example.org>'
    assert message['References'] == '<first@example.org> <previous@example.org> <new@example.org>'
    assert imap.sent[0]['Message-ID'] == message['Message-ID']
    assert len(imap.sent) == 1
    with service.database() as db:
        assert db.execute('SELECT count(*) FROM smtp_drafts').fetchone()[0] == 1
        draft, = db.execute('SELECT content FROM artifacts JOIN smtp_drafts ON key=artifact').fetchone()
        assert BytesParser(policy=policy.default).parsebytes(draft)['X-Unsent'] == '1'

    imap.validity = 2
    imap.messages = {
        1: (START - timedelta(days=1), incoming('<older@example.org>')),
        2: (now, incoming('<new@example.org>')),
        3: (now, incoming(None)),
    }
    assert service.ingest() == 1
    assert service.ingest() == 0
    other, = [email for email in service.inbox() if not email.message_id]
    assert other.id.startswith('imap:')


def test_allow_to_exact_domains_and_cc_fail_closed(config, mailbox):
    imap, smtp = mailbox
    config = yandex_config(config)
    transport = MailTransport.from_config(config.env(), mailbox=ImapMailbox.from_config(config.env()))
    assert transport.addresses('Staff <user@STAFF.example>, allowed@EXAMPLE.ORG') == (
        'user@staff.example', 'allowed@example.org')
    assert not transport.addresses('allowed@example.org, somebody@sub.staff.example')
    assert not transport.addresses('name@lookalike-staff.example')
    with Service(config, 'p01').database() as db:
        with db:
            queue_mail(db, 'mixed', 'mail_reply', ('allowed@example.org',), 'Reply', 'Text', START,
                       cc=('outside@invalid.example',))
        transport.flush(db)
        open_transport = replace(transport, allow_to=frozenset({'example.org', 'invalid.example'}))
        open_transport.flush(db)
        assert not smtp.sent and not imap.sent
        assert db.execute('SELECT artifact FROM smtp_drafts').fetchone()[0] == 'mixed'
    empty = MailTransport.from_config(FAKE_ENV | {'ASSISTANT_MAIL_ALLOW_TO': ''}, mailbox=transport.mailbox)
    assert not empty.addresses('allowed@example.org')


def multistatus(href, properties):
    return httpx.Response(207, text=f'<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                          f'<d:response><d:href>{href}</d:href><d:propstat><d:prop>{properties}</d:prop>'
                          f'<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>')


@pytest.fixture
def dav(monkeypatch):
    requests, stored = [], {}
    client = httpx.Client
    today = '''BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:today@example.org
DTSTART:20261208T093000Z
DTEND:20261208T100000Z
SUMMARY:Встреча из Яндекса
ATTENDEE:mailto:staff@staff.example
END:VEVENT
END:VCALENDAR'''
    def mock(request):
        requests.append((request.method, request.url.path))
        assert request.headers['Authorization'] == 'Basic Ym9zc0BleGFtcGxlLm9yZzpmaXh0dXJl'
        path = request.url.path
        if request.method == 'PROPFIND':
            if path == '/':
                return multistatus(path, '<d:current-user-principal><d:href>/principals/boss/</d:href>'
                                   '</d:current-user-principal>')
            if path == '/principals/boss/':
                return multistatus(path, '<c:calendar-home-set><d:href>/calendars/</d:href></c:calendar-home-set>')
            assert path == '/calendars/' and request.headers['Depth'] == '1'
            return multistatus('/calendars/main/', '<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>')
        if request.method == 'REPORT':
            assert path == '/calendars/main/' and b'<c:expand ' in request.content
            payload = '\n'.join([today, *[value.decode() for value in stored.values()]])
            return multistatus(path + 'response.ics', f'<c:calendar-data>{escape(payload)}</c:calendar-data>')
        if request.method == 'PUT':
            assert request.headers['If-None-Match'] == '*'
            if path in stored:
                return httpx.Response(412)
            stored[path] = request.content
            return httpx.Response(201)
        if request.method == 'GET':
            return httpx.Response(200, content=stored[path])
        pytest.fail(f'Unexpected DAV method {request.method}')

    monkeypatch.setattr('assistant.caldav_calendar.httpx.Client',
                        lambda **kwargs: client(transport=httpx.MockTransport(mock), **kwargs))
    return requests, stored


def test_calendar_reads_plan_and_writes_only_approved_followups(config, dav):
    requests, stored = dav
    config = yandex_config(config)
    service = Service(config, 'p01', clock=lambda: START)
    plan, _ = service.plan()
    event, = [event for event in plan.meetings if event.title == 'Встреча из Яндекса']
    assert event.start.strftime('%H:%M') == '12:30'
    assert event.attendees == ('staff@staff.example',)
    protocol = service.stage_protocol('review', '# Протокол\nВстреча: 2026-12-08T17:00 | '
                                      '2026-12-08T17:30 | Проверка отчёта', START,
                                      ('staff@staff.example', 'boss@example.org'))
    assert not stored
    assert 'Встречи в календаре · 1' in service.approve_protocol(protocol.id, protocol.revision)
    path, = stored.keys()
    payload = stored[path]
    assert b'ORGANIZER:mailto:boss@example.org' in payload
    assert b'ATTENDEE:mailto:staff@staff.example' in payload
    assert b'DTSTART:20261208T140000Z' in payload
    service.flush_calendar()
    assert requests.count(('PUT', path)) == 1
    # The server already stored the item but the local acknowledgment was lost.
    with service.database() as db, db:
        db.execute('DELETE FROM caldav_deliveries')
    service.flush_calendar()
    assert ('GET', path) in requests
    plan, _ = service.plan()
    assert sum(event.title == 'Проверка отчёта' for event in plan.meetings) == 1


def test_check_yandex_uses_only_read_calls(config, mailbox, dav, monkeypatch, capsys):
    imap, smtp = mailbox
    requests, stored = dav
    conf = yandex_config(config)
    imap.messages[1] = (START, incoming('<sample@example.org>'))
    monkeypatch.setattr('sys.argv', ['check_yandex.py', '--env-file', str(conf.env_file)])
    with pytest.raises(SystemExit) as exit:
        check_yandex.main()
    assert exit.value.code == 0
    assert 'писем во входящих: 1' in capsys.readouterr().out
    assert not imap.fetches and not imap.sent and not smtp.sent and not stored
    assert {method for method, _ in requests} == {'REPORT', 'PROPFIND'}
