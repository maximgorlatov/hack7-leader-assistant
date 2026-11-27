from __future__ import annotations

import json
import re
import socket
from dataclasses import replace
from datetime import timedelta
from email import policy
from email.parser import BytesParser
from time import time
from unittest.mock import AsyncMock

import httpx
import pytest
from telegram.request import HTTPXRequest

from assistant import bot as telegram
from assistant.agent import _stage_turn
from assistant.autonomy import DecisionKey, Feedback, MailDecision
from assistant.calendar_protection import ONE_ON_ONE, overlaps
from assistant.model_usage import model_call, track
from assistant.profile_store import Profiles
from assistant.providers import GigaChatProvider, chat_providers, make_provider
from assistant.service import Service
from assistant.topics import Workspace
from assistant.web import create_app
from test_integrations import run_async
from test_leader_day import DAY, GROUP, OWNER, FakeTelegram, config, mail, populate_mail

PROTOCOL = """# Планёрка SMB
Проверили дорожную карту.
## Поручения
- [ ] Анна Волкова: Сверить прогноз; срок: 2026-12-07
- [ ] Алексей Новиков: Проверить остатки; срок: 2026-12-08
- [ ] Павел Егоров: Сверить интеграцию; срок: 2026-12-11
"""
RECIPIENTS = ('p04@company.example',)


def test_pitch_offline_demo_through_telegram(config, monkeypatch):
    def no_connect(*_args, **_kwargs):
        raise AssertionError('Запрещён сетевой запрос в офлайн-прогоне')

    monkeypatch.setattr(socket.socket, 'connect', no_connect)
    monkeypatch.setattr(socket.socket, 'connect_ex', no_connect)
    config = replace(config, demo=True, confirm_expenses=True)
    now = DAY
    service = Service(config, 'p01', clock=lambda: now)
    fake = FakeTelegram()

    async def request(_request, *args, **kwargs):
        return await fake.request(*args, **kwargs)

    def service_factory(settings, profile, **options):
        options.setdefault('clock', lambda: now)
        return Service(settings, profile, **options)

    monkeypatch.setattr(HTTPXRequest, 'do_request', request)
    monkeypatch.setattr(telegram, 'Service', service_factory)
    app = telegram.build_application(config, AsyncMock())
    workspace = Workspace.load(config.topics)
    workspace.plan_path = config.state / f'telegram-plan-{GROUP}.json'
    populate_mail(config, [
        mail(1, subject='Отчёт Анны', category='отчёт'),
        mail(2, subject='Разовые расходы', category='расходы', from_email='p07@company.example',
             body='Согласуйте разовые внутренние расходы на курьера на сумму 15 000 ₽.'),
    ])
    draft = service.stage_protocol('pitch-meeting', PROTOCOL, now - timedelta(seconds=12), RECIPIENTS)
    assert not (service.directory / 'outbox').exists()

    async def tick():
        await telegram.tick_chat(app.bot, config, OWNER, 'p01', now, workspace=workspace)

    async def scenario():
        nonlocal now
        await app.initialize()
        try:
            await tick()
            fake.find('План на', 2, button='k:show:')
            fake.find('Сегодня', 3, button='l:open:')
            assert 'Разовые расходы' in str(service.plan()[0].approvals)
            protocol = fake.find('Протокол на утверждение', 4, button='p:approve:')
            await fake.press(app, protocol, 'p:edit:')
            prompt = fake.find('Отправьте исправленный протокол', 4)
            await fake.say(app, 4, 'дорожную карту => план работ', reply=prompt)
            edited = fake.find('план работ', 4, button='p:approve:')
            assert service.drafts()[0].id == draft.id
            await fake.press(app, edited, 'p:approve:')

            await tick()
            fake.find('Просрочено «Сверить прогноз»', 5)
            await fake.say(app, 6, '/tasks')
            board = fake.find('Поручения и контроль', 5, button='j:remind:')
            assert 'Просрочено 1 · Сегодня 1 · В срок 1' in board['text']
            await fake.press(app, board, 'j:remind:')
            fake.find('локальную очередь Outlook', 5)
            await fake.press(app, board, 'j:move:')
            prompt = fake.find('Введите новый срок', 5)
            await fake.say(app, 5, '2026-12-10', reply=prompt)
            fake.find('Новый срок поручения', 5)
            board = fake.find('Поручения и контроль', 5, button='j:close:')
            await fake.press(app, board, 'j:close:')
            fake.find('Поручение закрыто', 5)
            with service.database() as db:
                kinds = {row[0] for row in db.execute('SELECT kind FROM artifacts')}
                assert {'protocol', 'assignment', 'overdue', 'assignment_reminder', 'assignment_extended'} <= kinds
                content, = db.execute("SELECT content FROM artifacts WHERE kind='assignment_reminder'").fetchone()
                addressed = BytesParser(policy=policy.default).parsebytes(content)
                assert addressed['To'].addresses[0].addr_spec == 'p04@company.example'

            await fake.say(app, 6, '/brief Анна Волкова')
            brief = fake.find('Сводка к 1:1 · Анна Волкова', 2)
            assert 'Отчёт Анны' in brief['text'] and 'Сверить прогноз' in brief['text'] and 'Спросить' in brief['text']
            await fake.say(app, 2, '/protect')
            offer = fake.find('Свободные слоты', 2, button='k:add:')
            blocks = service.protected_proposals(now.date())
            assert {block.category for block in blocks} == {'стратегия', ONE_ON_ONE}
            await fake.press(app, offer, 'k:add:')
            fake.find('Защищённые блоки добавлены', 2)
            await fake.press(app, offer, 'k:add:')
            fake.find('Блоки уже добавлены', 2)
            block = next(item for item in blocks if item.category == ONE_ON_ONE)
            conflict = service.stage_protocol(
                'calendar-conflict',
                f'# Проверка защиты\nВстреча: {block.start.isoformat()} | {block.end.isoformat()} | Новая встреча',
                now - timedelta(seconds=1), RECIPIENTS,
            )
            with pytest.raises(ValueError, match='Предлагаю'):
                service.approve_protocol(conflict.id, conflict.revision)
            assert service.drafts()[0].status == 'draft'
            await fake.say(app, 6, '/hours')
            hours = fake.find('Экономия времени', 6)
            assert 'медиана 12 с' in hours['text'] and 'Сохранено правок · 1' in hours['text']
            assert '50% (1/2)' in hours['text']
            now = block.start - timedelta(minutes=10)
            await tick()
            fake.find(f'Сводка к 1:1 · {block.title.removeprefix("1:1 с ")}', 2)
            now = DAY + timedelta(days=3, hours=9)
            before = len(fake.thread_messages(6))
            await tick()
            await tick()
            assert len(fake.thread_messages(6)) == before + 1
            weekly = fake.find('Стоимость модели', 6)['text']
            assert 'План' in weekly and 'Письма без вашего участия · 50% (1/2)' in weekly
        finally:
            await app.shutdown()

    run_async(scenario())


def test_web_form_binds_an_isolated_second_leader(config, monkeypatch):
    monkeypatch.setenv('WEB_TOKEN', 'pitch-fixture')
    app = create_app(config)
    form = {'id': 'pitch_second', 'telegram_chat': '777', 'name': 'Второй руководитель',
            'timezone': 'Europe/Moscow', 'style': 'Кратко', 'expense_limit_rub': '0', 'reminder_days': '2'}

    async def scenario():
        auth = {'Authorization': 'Bearer pitch-fixture'}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://local') as client:
            page = await client.get('/profiles/new', headers=auth)
            csrf = re.search(r'name="csrf" value="([a-f0-9]+)"', page.text)[1]
            response = await client.post('/profiles/new', data={**form, 'csrf': csrf}, headers=auth)
            assert response.status_code == 303
            rejected = await client.post('/profiles/new', data={**form, 'csrf': csrf, 'id': 'another'}, headers=auth)
            assert rejected.status_code == 422

    run_async(scenario())
    assert config.chats()[777] == 'pitch_second'
    assert Profiles(config).get('pitch_second').require_expense_confirmation
    one = Service(config, 'p01', clock=lambda: DAY)
    two = Service(config, 'pitch_second', clock=lambda: DAY)
    email = mail(1, subject='Отчёт')
    one.ingest(emails=[email])
    draft = one.stage_protocol('same', PROTOCOL, DAY - timedelta(seconds=1), RECIPIENTS)
    draft, _ = one.edit_protocol(draft.id, draft.revision, 'дорожную карту => план работ')
    one.approve_protocol(draft.id, draft.revision)
    proposal = MailDecision(DecisionKey('delegate', 'продажи', 'p02'), 'Проверьте расчёт')
    one.record_mail_feedback(email, (proposal,), Feedback.CONFIRMED)
    assert one.autonomy_rules() != two.autonomy_rules() == ()
    assert one.assignment_board() and not two.assignment_board()
    assert two.metrics()['mail_total'] == two.metrics()['corrections'] == 0
    assert 'дорожную карту' in two.stage_protocol('same', PROTOCOL, DAY - timedelta(seconds=1), RECIPIENTS).body
    assert one.directory != two.directory and one.dataset != two.dataset

    fake = FakeTelegram()

    async def request(_request, *args, **kwargs):
        return await fake.request(*args, **kwargs)

    monkeypatch.setattr(HTTPXRequest, 'do_request', request)
    bot = telegram.build_application(config, AsyncMock())

    async def telegram_access():
        await bot.initialize()
        try:
            second_chat = {'id': 777, 'type': 'private'}
            await fake.say(bot, None, '/profile', chat=second_chat, user_id=777)
            assert 'Второй руководитель' in fake.find('Ваш профиль', None)['text']
            other_chat = {'id': 778, 'type': 'private'}
            sent = len(fake.messages)
            await fake.say(bot, None, '/profile', chat=other_chat, user_id=778)
            assert len(fake.messages) == sent
            await fake.say(bot, None, '/id', chat=other_chat, user_id=778)
            assert '778' in fake.find('Ваш личный ID', None)['text']
        finally:
            await bot.shutdown()

    run_async(telegram_access())


def test_protected_slot_against_new_events_and_stale_button(config):
    service = Service(config, 'p01', clock=lambda: DAY)
    blocks = service.protected_proposals(DAY.date())
    block = next(item for item in blocks if item.category == ONE_ON_ONE)
    path = config.dataset / 'calendar.ics'
    path.write_text(
        'BEGIN:VCALENDAR\nBEGIN:VEVENT\nSUMMARY:Новое событие\n'
        f'DTSTART:{block.start:%Y%m%dT%H%M%S}\nDTEND:{block.end:%Y%m%dT%H%M%S}\nEND:VEVENT\nEND:VCALENDAR\n'
    )
    with pytest.raises(ValueError, match='слоты изменились'):
        service.reserve_protection(DAY.date(), service.protection_key(blocks))
    replacement = service.protected_proposals(DAY.date())
    assert not overlaps(block.start, block.end, replacement)
    assert service.reserve_protection(DAY.date(), service.protection_key(replacement)) == len(replacement)
    assert not service.protected_proposals(DAY.date())
    conflicts = []
    protected = replacement[0]
    offers, rejected = _stage_turn(
        service, 'Поставь встречу', 'Проверяю', [
            {'kind': 'meeting', 'body': 'Новая встреча',
             'start': protected.start.isoformat(), 'end': protected.end.isoformat()},
        ], 'test', conflicts=conflicts,
    )
    assert not offers and not rejected and 'Предлагаю' in conflicts[0]


def test_gigachat_oauth_refresh_missing_key_and_ruble_ledger(config, monkeypatch):
    monkeypatch.setenv('MODEL_TARIFFS_RUB', '{"gigachat/GigaChat":[100,200]}')
    service = Service(config, 'p01', clock=lambda: DAY)
    requests = []
    remaining = 2

    def handler(request):
        nonlocal remaining
        if request.url.path.endswith('/oauth'):
            assert request.headers['Authorization'] == 'Basic fake'
            assert re.fullmatch(r'[a-f0-9-]{36}', request.headers['RqUID'])
            assert request.content == b'scope=GIGACHAT_API_PERS'
            requests.append('oauth')
            return httpx.Response(200, json={'access_token': f'token-{len(requests)}',
                                            'expires_at': (time() + 1800) * 1000})
        assert request.url.host == 'api.giga.chat'
        assert request.headers['Authorization'].startswith('Bearer token-')
        assert json.loads(request.content)['model'] == 'GigaChat'
        requests.append('completion')
        if remaining == 1:
            remaining -= 1
            return httpx.Response(401)
        if remaining:
            remaining -= 1
        return httpx.Response(200, json={'choices': [{'message': {'content': 'Ответ'}}],
                                        'usage': {'prompt_tokens': 1000, 'completion_tokens': 500}})

    with pytest.raises(ValueError, match='GIGACHAT_AUTH_KEY'):
        make_provider('gigachat')
    assert isinstance(chat_providers({'MODEL_PROVIDER': 'gigachat', 'GIGACHAT_AUTH_KEY': 'fake'})[0],
                      GigaChatProvider)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        giga = GigaChatProvider('fake', client=client)
        with track(service, 'mail', 'one'):
            assert giga.respond('Письмо') == 'Ответ'
        with track(service, 'meeting', 'one'):
            assert giga.respond('Первая реплика') == 'Ответ'
            assert giga.respond('Вторая реплика') == 'Ответ'
        with track(service, 'protocol', 'one'), model_call('gigachat', 'GigaChat') as usage:
            usage.update(prompt_tokens=2000, completion_tokens=500)
    assert requests.count('oauth') == 2
    metrics = service.metrics()
    assert metrics['costs']['mail']['average'] == .2
    assert metrics['costs']['protocol']['average'] == .3
    assert metrics['costs']['meeting']['average'] == .4
    assert metrics['total_tokens'] == 7000
    assert '0 ₽ за вызовы модели' in telegram.metrics_text(metrics)
