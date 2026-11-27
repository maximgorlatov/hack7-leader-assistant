import json
from dataclasses import replace
from email import policy
from email.header import decode_header
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.request import HTTPXRequest

from assistant import bot as telegram
from assistant.delivery import SEED_MAIL
from assistant.meeting_assignment_telegram import TelegramMeetingAssignments
from assistant.models import DATASET
from assistant.service import Service
from test_integrations import run_async
from test_leader_day import FakeTelegram, config
from test_meeting_assignments import (DIMA, GROUP, NOW, OWNER, SPEECH, FakeBot, button, fixture_settings,
                                      handled, update)
from tools.seed_real_mail import main, seed_mail, select_mail

IVAN = 'ivan@yandex.test'
ORGANIZER = 'sender@yandex.test'
MAPPED = 'dima@yandex.test'
FALLBACK = 'crew@yandex.test'


def enable_delivery(settings, *, fallback=FALLBACK):
    with settings.env_file.open('a', encoding='utf-8') as env:
        env.write(f'ASSISTANT_SEED_TO={IVAN}\n'
                  f'ASSISTANT_SEED_SENDERS=\'[{{"email":"{ORGANIZER}","password":"fixture"}}]\'\n'
                  f'ASSISTANT_INVITE_FROM={ORGANIZER}\n'
                  'ASSISTANT_SMTP_HOST=smtp.yandex.ru\n'
                  f'ASSISTANT_SMTP_FROM={IVAN}\nASSISTANT_SMTP_USER={IVAN}\nASSISTANT_SMTP_PASSWORD=fixture\n'
                  f'ASSISTANT_SMTP_RECIPIENTS=\'{{"p03@company.example":"{MAPPED}"}}\'\n'
                  f'ASSISTANT_SMTP_FALLBACK_TO={fallback}\n')


@pytest.fixture
def smtp(monkeypatch):
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, *, timeout, context):
            assert (host, port, timeout) == ('smtp.yandex.ru', 465, 10)
            assert context.check_hostname

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def login(self, user, password):
            assert user in (ORGANIZER, IVAN) and password == 'fixture'
            self.user = user

        def send_message(self, message, *, from_addr, to_addrs):
            assert self.user == from_addr
            sent.append((BytesParser(policy=policy.SMTP).parsebytes(message.as_bytes()), tuple(to_addrs)))
            return {}

    monkeypatch.setattr('assistant.delivery.smtplib.SMTP_SSL', FakeSMTP)
    return sent


def test_seed_and_threaded_reply_from_the_demo_board(config, tmp_path, monkeypatch, smtp):
    settings = replace(config, dataset=DATASET, demo=True, mail_matrix=True)
    enable_delivery(settings, fallback='')
    monkeypatch.chdir(tmp_path)
    Path('profiles').symlink_to(settings.profiles, target_is_directory=True)

    main(['--dry-run', '--limit', '2'])
    assert not smtp and not SEED_MAIL.exists()
    emails = select_mail(settings, 10)
    assert len(emails) == 10
    assert [mail.id for mail in emails[:5]] == ['m001', 'm007', 'm009', 'm017', 'm026']
    seed_mail(emails, settings.dotenv())
    manifest = json.loads(SEED_MAIL.read_text())
    assert set(manifest) == {mail.id for mail in emails}
    for (message, envelope), mail in zip(smtp, emails, strict=True):
        assert envelope == (IVAN,)
        raw_from = dict(message.raw_items())['From']
        display_name = raw_from.rsplit(' <', 1)[0].strip()
        decoded = ''.join(text.decode(charset or 'ascii') if isinstance(text, bytes) else text
                          for text, charset in decode_header(display_name))
        assert decoded.strip('"') == mail.from_name
        assert message['From'].addresses[0].addr_spec == manifest[mail.id]['address'] == ORGANIZER
        assert message['Subject'] == mail.subject
        assert message.get_content().replace('\r\n', '\n').rstrip('\n') == mail.body.rstrip('\n')
        assert message['Message-ID'] == manifest[mail.id]['message_id']
    smtp.clear()
    fake = FakeTelegram()

    async def request(_, *args, **kwargs):
        return await fake.request(*args, **kwargs)

    monkeypatch.setattr(HTTPXRequest, 'do_request', request)

    async def scenario():
        async with telegram.build_application(settings, AsyncMock()) as app:
            for index in range(2):
                await fake.say(app, 3, '/reset_mail_demo')
                assert len(smtp) == index
                summary = fake.find('80 непрочитанных', 3, button='l:open:0:')
                await fake.press(app, summary, 'l:open:0:')
                first = fake.find(emails[0].subject, 3, button='m:approve:')
                await fake.press(app, first, 'm:approve:')
                assert len(smtp) == index + 1
                reply, envelope = smtp[-1]
                assert envelope == (ORGANIZER,) and reply['To'] == ORGANIZER
                assert reply['From'] == IVAN and reply['Subject'] == f'Re: {emails[0].subject}'
                current = json.loads(SEED_MAIL.read_text())[emails[0].id]['message_id']
                assert reply['In-Reply-To'] == reply['References'] == current
                await fake.press(app, first, 'm:approve:')
                assert len(smtp) == index + 1
                if index == 0:
                    seed_mail(emails[:1], settings.dotenv())
                    smtp.pop()
                    reseeded = json.loads(SEED_MAIL.read_text())
                    assert set(reseeded) == {emails[0].id} and reseeded[emails[0].id]['message_id'] != current

    run_async(scenario())


@pytest.mark.parametrize('enabled', [True, False])
def test_send_all_keeps_telegram_and_sends_tasks_and_calendar_invites(tmp_path, smtp, enabled):
    settings = replace(fixture_settings(tmp_path), demo=True)
    settings.env_file.write_text(f'TELEGRAM_CHATS={{"{OWNER}":"p01","{DIMA}":"p03"}}\nMODEL_PROVIDER=rules\n')
    if enabled:
        enable_delivery(settings)
    workspace = telegram.Workspace(GROUP, {'mail': 1, 'meetings': 2, 'day_plan': 3, 'tasks': 4,
                                         'assistant': 5, 'team': 6})
    service = Service(settings, 'p01', clock=lambda: NOW)
    bot = FakeBot()
    ui = telegram.TelegramUI(settings, AsyncMock(), providers=(), workspace=workspace)
    ui.service = AsyncMock(return_value=service)
    handler = TelegramMeetingAssignments(ui)
    context = SimpleNamespace(bot=bot, chat_data={})

    async def scenario():
        draft = service.stage_protocol('demo-fixture', '# Внедрение ИИ-агентов\n\nЗапускаем внедрение.',
                                       NOW, (), leader_absent=True)
        await telegram.send_draft(bot, workspace.destination(telegram.Event.PROTOCOL_APPROVAL), service, draft)
        protocol = bot.messages[-1]
        service.approve_protocol(draft.id, draft.revision)
        text = update(bot, sender=OWNER, chat=GROUP, thread=2, quoted=protocol, text=SPEECH)
        await handled(handler.message(text, context))
        send = button(bot.messages[-1], 'Отправить всё')
        assert not smtp
        approval = update(bot, sender=OWNER, chat=GROUP, thread=2, callback=send)
        await handled(handler.callback(approval, context))
        assert bot.find('Дима, привет.', chat=DIMA)
        assert bot.find('Поручения и приглашения отправлены', chat=GROUP)
        assert len(smtp) == (5 if enabled else 0)
        await handled(handler.callback(approval, context))
        assert len(smtp) == (5 if enabled else 0)

    run_async(scenario())
    assert len(tuple(service.directory.glob('calendar/*.ics'))) == 2
    assert len(tuple(service.directory.glob('outbox/*.eml'))) == (3 if enabled else 2)
    if enabled:
        tasks = [(message, to) for message, to in smtp if message['From'] == IVAN]
        assert [to for _, to in tasks] == [(MAPPED,), (FALLBACK,), (FALLBACK,)]
        assert all(message['To'] == to[0] for message, to in tasks)
        invites = [(message, to) for message, to in smtp if message['From'] == ORGANIZER]
        assert len(invites) == 2
        dates = {'20261127T180000': '20261127T181500', '20261130T110000': '20261130T113000'}
        uids = set()
        for message, to in invites:
            assert to == (IVAN,) and message['To'] == IVAN
            part = message.get_body(preferencelist=('calendar',))
            assert part.get_param('method') == 'REQUEST'
            lines = part.get_content().splitlines()
            assert 'METHOD:REQUEST' in lines and 'TZID:Europe/Moscow' in lines
            assert f'ORGANIZER:mailto:{ORGANIZER}' in lines
            assert [line for line in lines if line.startswith('ATTENDEE')] == [f'ATTENDEE;RSVP=TRUE:mailto:{IVAN}']
            start = next(line.split(':')[1] for line in lines if line.startswith('DTSTART;TZID='))
            assert f'DTEND;TZID=Europe/Moscow:{dates[start]}' in lines
            uids.add(next(line for line in lines if line.startswith('UID:')))
        assert len(uids) == 2
        assert all(any(uid in path.read_text() for path in service.directory.glob('calendar/*.ics')) for uid in uids)


def test_protocol_event_with_empty_fallback_sends_only_the_invite(config, smtp):
    settings = replace(config, demo=True)
    enable_delivery(settings, fallback='')
    service = Service(settings, 'p01', clock=lambda: NOW)
    draft = service.stage_protocol('demo-test', 'Встреча\n\nВстреча: 2026-11-30T12:00 | 2026-11-30T12:30 | Сверка',
                                   NOW, ('unknown@company.example',))
    service.approve_protocol(draft.id, draft.revision)
    service.flush_demo_mail()
    service.flush_calendar()
    (invite, to), = smtp
    assert invite['Subject'] == 'Сверка' and to == (IVAN,)
    assert 'DTSTART;TZID=Europe/Moscow:20261130T120000' in invite.get_body(('calendar',)).get_content()
    assert len(tuple(service.directory.glob('outbox/*.eml'))) == 1
