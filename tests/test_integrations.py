from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from email import policy
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from xml.etree.ElementTree import fromstring
from zoneinfo import ZoneInfo

import httpx
import pytest
from telegram.constants import ParseMode

from assistant import service as runtime
from assistant.bot import TelegramUI, _scope, build_application, send_hours, send_plan, tick_chat
from assistant.demo import CUSTOMER_DEMO_DAY, new_run, run_day
from assistant.autonomy import DecisionKey, MailDecision
from assistant.mail_cards import MailCard, MailResponse
from assistant.models import Action, Email, Organization
from assistant.morning import MorningPlan
from assistant.profile_store import Profiles
from assistant.providers import CompatibleProvider, make_provider
from assistant.service import Service
from assistant.settings import Settings
from assistant.triage import PEOPLE, Decision
from assistant.voice import Deepgram
from assistant.web import create_app

MOSCOW = ZoneInfo('Europe/Moscow')
MORNING = datetime(2026, 12, 8, 8, 30, tzinfo=MOSCOW)
PROTOCOL = """Разбор прогноза <SMB>
Обновим дорожную карту.
## Поручения
- [ ] Анна Волкова: Проверить прогноз; срок: 2026-12-09
Встреча: 2026-12-10T11:00 | 2026-12-10T11:30 | Сверка прогноза
"""
RECIPIENTS = ('p04@company.example', 'p07@company.example')


def wakeable_loop():
    # Periodic wakeups let offline tests run where the sandbox blocks the loop's socketpair.
    loop = asyncio.new_event_loop()

    def wake() -> None:
        loop.call_later(.01, wake)

    wake()
    return loop


def run_async(coroutine):
    with asyncio.Runner(loop_factory=wakeable_loop) as runner:
        return runner.run(coroutine)


@pytest.fixture
def settings(tmp_path, org_dataset):
    env = tmp_path / '.env'
    env.write_text('WEB_TOKEN=demo-secret\nMODEL_PROVIDER=rules\nTELEGRAM_BOT_TOKEN=12345:fake\n'
                   'TELEGRAM_CHATS={"123":"p01","456":"elena_savelieva"}\n', encoding='utf-8')
    return Settings(env_file=env, profiles=Path('profiles').absolute(), state=tmp_path / 'state',
                    dataset=org_dataset)


def outlook(service):
    return {
        row['kind']: BytesParser(policy=policy.default).parsebytes((service.directory / 'outbox' / row['file']).read_bytes())
        for row in map(json.loads, (service.directory / 'outbox' / 'journal.jsonl').read_text().splitlines())
    }


def test_protocol_approval_learning_metrics_and_retry(settings, monkeypatch):
    service = Service(settings, 'p01', clock=lambda: MORNING)
    ended = MORNING - timedelta(seconds=19)
    draft = service.stage_protocol('meeting-1', PROTOCOL, ended, RECIPIENTS)
    assert draft == service.stage_protocol('meeting-1', PROTOCOL, ended, RECIPIENTS)
    assert len(service.drafts(unannounced=True)) == 1
    service.mark_announced(draft.id)
    assert not service.drafts(unannounced=True)
    assert not (service.directory / 'outbox').exists()
    edited, rule = service.edit_protocol(draft.id, draft.revision, 'Было дорожную карту. Стало план работ.')
    assert 'Обновим план работ.' in edited.body
    assert 'дорожную карту' in rule and 'план работ' in rule
    with pytest.raises(ValueError, match='Версия'):
        service.approve_protocol(draft.id, draft.revision)

    with monkeypatch.context() as context:
        def fail_export(*args):
            raise OSError('outbox temporarily unavailable')

        context.setattr(runtime, 'materialize', fail_export)
        with pytest.raises(OSError):
            service.approve_protocol(edited.id, edited.revision)

    assert 'уже утверждён' in service.approve_protocol(edited.id, edited.revision)
    assert not service.drafts()
    messages = outlook(service)
    assert set(messages) == {'protocol', 'assignment'}
    assert {a.addr_spec for a in messages['protocol']['To'].addresses} == set(RECIPIENTS)
    assert 'Обновим план работ.' in messages['protocol'].get_body().get_content()
    assert messages['assignment']['To'].addresses[0].addr_spec == RECIPIENTS[0]
    calendars = list((service.directory / 'calendar').glob('*.ics'))
    assert len(calendars) == 1 and 'DTSTART:20261210T080000Z' in calendars[0].read_text()
    with service.registry() as registry:
        (task,) = registry.assignments()
        assert task.owner == 'Анна Волкова' and task.deadline[0] == date(2026, 12, 9)
    assert service.remind() == 1
    assert service.remind() == 0
    assert service.remind(date(2026, 12, 10)) == 1
    assert set(outlook(service)) == {'protocol', 'assignment', 'due_soon', 'overdue'}
    with service.registry() as registry:
        registry.close(task.id, MORNING.date())
    followup = service.stage_protocol('meeting-2', 'Следующая встреча\nСверим дорожную карту.', ended, RECIPIENTS)
    assert 'Сверим план работ.' in followup.body
    service.morning_sent(MORNING.date(), mark=True)
    metrics = service.metrics()
    assert metrics['protocol_seconds'] == 19 and metrics['protocols'] == 2
    assert metrics['minutes_counts']['plan'] == 1 and metrics['reminders'] > 0
    assert metrics['hours'] == .67
    assert metrics['minutes_by_kind'] == {'mail': 0, 'protocol': 30, 'plan': 10, 'meeting': 0}
    assert metrics['tasks']['closed_first'] == 1 and metrics['corrections'] == 1
    assert 'assignments_dispatched' in {event['kind'] for event in service.events()}

    another = Service(settings, 'elena_savelieva', clock=lambda: MORNING)
    assert another.metrics()['protocols'] == another.metrics()['corrections'] == 0
    assert 'дорожную карту' in another.stage_protocol('meeting-1', PROTOCOL, ended, RECIPIENTS).body


def test_protocol_full_text_and_validation(settings):
    service = Service(settings, 'p01', clock=lambda: MORNING)
    start = MORNING - timedelta(minutes=1)
    with pytest.raises(ValueError, match='адреса'):
        service.stage_protocol('missing-address', PROTOCOL, start, ())
    with pytest.raises(ValueError, match='будущем'):
        service.stage_protocol('future', PROTOCOL, MORNING + timedelta(days=1), RECIPIENTS)
    with pytest.raises(ValueError, match='Формат встречи'):
        service.stage_protocol('invalid-event', 'Отчёт\nВстреча: a | b | c', start, RECIPIENTS)
    draft = service.stage_protocol('original', PROTOCOL, start, RECIPIENTS)
    full_text = PROTOCOL.replace('Обновим дорожную карту.', 'Решение по прогнозу принято.')
    updated, rule = service.edit_protocol(draft.id, draft.revision, full_text)
    assert updated.body == full_text.strip()
    assert 'Решение по прогнозу принято.' in rule
    new_draft = service.stage_protocol('new', PROTOCOL, start, RECIPIENTS)
    assert 'Решение по прогнозу принято.' in new_draft.body


def sample_email(identifier, subject, *, category='', body='Уточните детали', sender='client@example.org'):
    return Email(identifier, MORNING - timedelta(minutes=1), 'Отправитель', sender, 'коллега',
                 'p01@company.example', subject, body, category)


def test_mail_decisions_and_learning(settings):
    service = Service(settings, 'p01', clock=lambda: MORNING)
    handwritten = sample_email('1', 'Нестандартный запрос')
    reject = sample_email('2', 'Приглашение на разбор')
    delegate = sample_email('3', 'Запрос без категории')
    approve = sample_email('4', 'Согласование заявки', category='кадры')
    assert service.ingest(emails=[handwritten, reject, delegate, approve]) == 4
    assert service.ingest(emails=[handwritten, reject]) == 0
    ids = service.plan()[1]
    rule = service.correct_mail(ids['1'], 'в сводку | Раздел «Внутренние заявки»')
    assert 'в сводку' in rule
    service.resolve_mail(ids['2'], 'reject')
    assert 'Ольга Смирнова' in service.resolve_mail(ids['3'], 'delegate', 'sales')
    assert 'спросить руководителя' in service.correct_mail(ids['4'], 'игнорировать | Уточнить вид заявки')
    service.resolve_mail(ids['4'], 'approve')
    with pytest.raises(ValueError, match='уже принято'):
        service.resolve_mail(ids['4'], 'approve')

    assert service.ingest(emails=[
        replace(handwritten, id='5', body='Дополнение к деталям'),
        replace(approve, id='6', body='Новая кадровая заявка'),
    ]) == 2
    plan, _ = service.plan()
    assert any(email.id == '6' and 'Уточнить вид заявки' in decision.reason for email, decision in plan.approvals)
    assert all(email.id not in ('1', '2', '3', '4', '5') for email, _ in plan.approvals)
    metrics = service.metrics()
    assert metrics['mail_total'] == 6 and metrics['mail_pending'] == 1
    assert metrics['mail_decided'] == 4 and metrics['mail_autonomous'] == 1
    assert metrics['corrections'] == 2
    assert set(outlook(service)) >= {'mail_decision', 'mail_delegated'}


def test_original_expense_journal_and_mail_written_together(settings, monkeypatch):
    service = Service(settings, 'p01', clock=lambda: MORNING)
    expense = sample_email('expense', 'Разовые внутренние расходы на курьера', category='расходы',
                           sender='p07@company.example',
                           body='Согласуйте разовые внутренние расходы на курьера на сумму 15 000 ₽.')
    with monkeypatch.context() as context:
        def fail_mail(*args):
            raise RuntimeError('delivery crashed')

        context.setattr(runtime, 'queue_mail', fail_mail)
        with pytest.raises(RuntimeError):
            service.ingest(emails=[expense])
    assert service.ingest(emails=[expense]) == 1
    with service.database() as db:
        assert db.execute('SELECT count(*) FROM expense_approvals').fetchone()[0] == 1
        assert db.execute('SELECT first_action FROM mail_items').fetchone()[0] == Action.AUTO
    assert 'expense_approved' in outlook(service)


def test_scheduler_uses_chat_timezone_and_sends_only_once(settings, tmp_path):
    tasks = (
        f't{i},Проверить таблицу поставок и уточнить срок доставки партии {i},'
        'Иван Петров,2026-12-07,в работе,План\n'
        for i in range(1, 9)
    )
    (tmp_path / 'tasks.csv').write_text('id,task,owner,due,status,source\n' + ''.join(tasks), encoding='utf-8')
    settings = replace(settings, dataset=tmp_path)
    bot = AsyncMock()
    before = MORNING.astimezone(UTC) - timedelta(seconds=1)
    at = MORNING.astimezone(UTC)

    async def scenario():
        await tick_chat(bot, settings, 123, 'p01', before)
        assert bot.send_message.await_count == 0
        await tick_chat(bot, settings, 123, 'p01', at)
        messages = [call.args for call in bot.send_message.await_args_list]
        assert any(chat == 123 and '<b>План на' in message for chat, message in messages)
        summary, = bot.send_message.await_args_list
        button, = summary.kwargs['reply_markup'].inline_keyboard[0]
        assert button.text == 'Показать всё'
        assert app.handlers[0][1].pattern.fullmatch(button.callback_data)
        count = bot.send_message.await_count
        await tick_chat(bot, settings, 123, 'p01', at)
        assert bot.send_message.await_count == count

    app = build_application(settings, AsyncMock())
    run_async(scenario())
    assert app.bot.defaults.parse_mode == ParseMode.HTML
    assert len(app.handlers[0]) == 3


def test_short_plan_sends_complete_mail_card_with_safe_html(tmp_path):
    email = Email('m009', MORNING, 'Мария <HR>', 'p06@company.example', 'коллега', 'p01@company.example',
                  'Отпуск <b>сотрудника</b>', 'Запрос </blockquote> & 2026-12-26. ' + 'Подробности ' * 50, 'кадры')
    reason = f'{PEOPLE} Для писем от {email.from_email} с темой «{email.subject}» — спросить руководителя. Уточнить <замену>'
    decision = Decision(Action.ASK, reason, 'mandatory', draft='Спасибо & <ответ>.')
    plan = MorningPlan(MORNING.date(), 'Иван', (), (), (), ((email, decision),), ())
    proposal = MailDecision(DecisionKey('reply', 'отпуск'), decision.draft)
    card = MailCard(9, email, decision, 1, proposal, MailResponse(decision.draft))
    service = SimpleNamespace(plan=lambda _: (plan, {'m009': 9}), profile=SimpleNamespace(id='p01', timezone=MOSCOW),
                              directory=tmp_path, mail_card=lambda _: card, organization=lambda: Organization(()))
    bot = AsyncMock()
    run_async(send_plan(bot, 123, service))
    agenda, publication = bot.send_message.await_args_list
    assert agenda.kwargs.get('reply_markup') is None
    assert '<b>✋ Нужно ваше решение</b>' in agenda.args[1]
    assert all(call.kwargs['parse_mode'] == ParseMode.HTML for call in (agenda, publication))
    html = publication.args[1]
    assert html.count('<blockquote expandable>') == 2
    parsed = fromstring('<message>' + html.replace('<blockquote expandable>', '<blockquote expandable="">')
                        + '</message>')
    assert parsed.text.startswith('📬 От: Мария <HR> · 08.12, 08:30')
    assert [tag.tag for tag in parsed] == ['b', 'b', 'blockquote', 'b', 'b', 'blockquote']
    assert parsed[0].text == email.subject
    assert parsed[2].text == email.body
    assert parsed[3].tail.strip() == 'Ответить · Уточнить <замену>'
    assert parsed[5].text == decision.draft
    rows = publication.kwargs['reply_markup'].inline_keyboard
    assert [[button.text for button in row] for row in rows] == [
        ['✅ Отправить', '✏️ Поправить'], ['👉 Поручить другому'], ['❌ Не отвечать'],
    ]
    assert [button.callback_data for row in rows for button in row] == [
        f'm:{action}:9:1:{_scope(service)}' for action in ('approve', 'edit', 'delegate', 'reject')
    ]


def test_telegram_commands_format_protocol_metrics_profile_and_start(settings):
    service = Service(settings, 'p01', clock=lambda: MORNING)
    service.profile = replace(service.profile, name='Иван <Петров>', goals=('Сверить A & B',))
    draft = service.stage_protocol('formatting', PROTOCOL + 'Подробности 😀 ' * 400,
                                   MORNING - timedelta(seconds=3), RECIPIENTS)
    bot = AsyncMock()
    ui = TelegramUI(settings, AsyncMock(), ())
    ui.service = AsyncMock(return_value=service)
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=123), effective_message=SimpleNamespace())
    context = SimpleNamespace(bot=bot)

    async def send(command):
        update.effective_message.text = command
        bot.reset_mock()
        await ui.command(update, context)
        return bot.send_message.await_args_list[:]

    async def scenario():
        calls = await send('/protocol')
        assert len(calls) > 1
        assert '📝 <b>Протокол на утверждение</b>' in calls[0].args[1]
        assert '<b>Поручения</b>' in calls[0].args[1]
        assert '• Анна Волкова: Проверить прогноз; срок: 9 дек 2026' in calls[0].args[1]
        assert not any(call.kwargs.get('reply_markup') for call in calls[:-1])
        buttons, = calls[-1].kwargs['reply_markup'].inline_keyboard
        assert [button.callback_data for button in buttons] == [
            f'p:{action}:{draft.id}:{draft.revision}:{_scope(service)}' for action in ('approve', 'edit')
        ]

        metrics = await send('/metrics')
        assert '📊 <b>Неделя с 7 декабря</b>' in metrics[0].args[1]
        assert 'От встречи до черновика · 3 с' in metrics[0].args[1]
        service.profile = replace(service.profile, time_assumptions=replace(
            service.profile.time_assumptions, delegated_meetings_per_week=2,
        ))
        hours = await send('/hours')
        assert 'Экономия времени (оценка) · 1,25 ч' in hours[0].args[1]
        assert 'Делегированные встречи · 2 × 30 мин = 1,00 ч' in hours[0].args[1]
        assert 'Напоминания · 0' in hours[0].args[1]
        profile = await send('/profile')
        assert '👤 <b>Ваш профиль</b>' in profile[0].args[1]
        assert 'Иван &lt;Петров&gt;' in profile[0].args[1] and 'Сверить A &amp; B' in profile[0].args[1]
        start = await send('/start')
        assert '👋 <b>Ваш помощник</b>' in start[0].args[1]
        assert '<b>План на' in start[1].args[1]

        for call in (*calls, *metrics, *profile, *start):
            html = call.args[1]
            assert call.kwargs['parse_mode'] == ParseMode.HTML
            assert not re.search(r'\b\d{4}-\d\d-\d\d\b', html)
            parsed = fromstring(f'<message>{html}</message>')
            assert {tag.tag for tag in parsed.iter()} <= {'message', 'b', 'i', 'code'}
            assert len(''.join(parsed.itertext()).encode('utf-16-le')) // 2 <= 4096

    run_async(scenario())


def test_telegram_credentials_only_from_dotenv(settings, monkeypatch):
    settings.env_file.write_text('WEB_TOKEN=demo-secret\n', encoding='utf-8')
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', '12345:ignored')
    monkeypatch.setenv('TELEGRAM_CHATS', '{"123":"p01"}')
    assert not settings.chats()
    with pytest.raises(ValueError, match='TELEGRAM_BOT_TOKEN'):
        build_application(settings)


def test_telegram_voice_and_callback_scope(settings):
    fake_bot = AsyncMock()
    fake_bot.send_message.return_value.message_id = 42
    stt = AsyncMock(return_value='Было дорожную карту. Стало план работ.')
    ui = TelegramUI(settings, stt)
    service = Service(settings, 'p01')
    ended = datetime.now(UTC) - timedelta(seconds=2)
    draft = service.stage_protocol('recording', PROTOCOL, ended, RECIPIENTS)
    fake_file = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(b'ogg')))
    voice = SimpleNamespace(file_size=3, get_file=AsyncMock(return_value=fake_file))
    context = SimpleNamespace(bot=fake_bot, chat_data={})
    query = SimpleNamespace(data=f'p:edit:{draft.id}:{draft.revision}:{_scope(service)}', answer=AsyncMock(),
                            edit_message_reply_markup=AsyncMock())
    update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=123, type='private'),
                             effective_message=SimpleNamespace(voice=voice, reply_to_message=None))

    async def scenario():
        await ui.callback(update, context)
        await ui.edit(update, context)
        stt.assert_awaited_once_with(b'ogg')
        assert 'план работ' in service.drafts()[0].body
        assert any('Запомнил правило' in call.args[1] for call in fake_bot.send_message.await_args_list)
        assert any('&lt;SMB&gt;' in call.args[1] for call in fake_bot.send_message.await_args_list)
        query.data = f'p:approve:{draft.id}:2:0000000000'
        await ui.callback(update, context)
        assert service.drafts()[0].status == 'draft'
        update.effective_chat.id = 999
        query.data = f'p:approve:{draft.id}:2:{_scope(service)}'
        await ui.callback(update, context)
        assert service.drafts()[0].status == 'draft'
        update.effective_chat.id = 123
        await ui.callback(update, context)
        assert not service.drafts()
        assert 'protocol' in outlook(service)

    run_async(scenario())


def test_yaml_profile_creation_edit_and_web_auth(settings):
    app = create_app(settings)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://stand') as client:
            assert (await client.get('/')).headers['location'] == '/login'
            assert (await client.get('/dashboard?profile=p01')).status_code == 401
            assert (await client.post('/login', data={'token': 'wrong'})).status_code == 401
            login = await client.post('/login', data={'token': 'demo-secret'})
            assert login.status_code == 303
            assert 'HttpOnly' in login.headers['set-cookie'] and 'demo-secret' not in login.headers['set-cookie']
            editor = await client.get('/profiles/new')
            assert 'Подключить руководителя' in editor.text
            csrf = re.search(r'name="csrf" value="([a-f0-9]+)"', editor.text)[1]
            data = dict(id='pitch', name='<Новый руководитель>', timezone='Asia/Yekaterinburg',
                        style='Начинать с решения.', expense_limit_rub='4000', reminder_days='3',
                        operations_assignee='Директор по ИТ',
                        goals='Цель 1\nЦель 2', vip_senders='vip@example.org', always_ask='календарь\nРиски',
                        minutes_per_email='3', minutes_per_meeting='40', minutes_per_protocol='20',
                        delegated_meetings_per_week='2', title_0='Фокус', start_0='10:00', end_0='11:00',
                        weekdays_0=['tue', 'thu'])
            assert (await client.post('/profiles/new', data=data)).status_code == 403
            created = await client.post('/profiles/new', data={**data, 'csrf': csrf})
            assert created.status_code == 303 and created.headers['location'] == '/?profile=pitch'
            assert (await client.post('/profiles/new', data={**data, 'csrf': csrf})).status_code == 422
            page = await client.get('/?profile=pitch')
            assert '&lt;Новый руководитель&gt;' in page.text and 'Лента событий' in page.text
            assert '1,33 ч' in page.text
            form = await client.get('/profiles/pitch/edit')
            assert 'vip@example.org' in form.text and 'Фокус' in form.text
            assert 'name="operations_assignee" value="Директор по ИТ"' in form.text
            result = await client.post('/profiles/pitch/edit', data={**data, 'csrf': csrf, 'expense_limit_rub': '6500'})
            assert result.status_code == 303

    run_async(scenario())
    profiles = Profiles(settings)
    pitch = profiles.get('pitch')
    assert pitch.expense_limit_rub == 6500 and pitch.goals == ('Цель 1', 'Цель 2')
    assert pitch.protected_slots[0].weekdays == (1, 3)
    assert pitch.time_assumptions.minutes_per_email == 3
    assert pitch.operations_assignee == 'Директор по ИТ'
    assert profiles.get('p01').expense_limit_rub == 20000
    assert (settings.state / 'profiles' / 'pitch.yaml').is_file()
    service = Service(settings, 'pitch', clock=lambda: MORNING)
    service.ingest(emails=[sample_email('vip', 'Рассылка', category='рассылка', sender='vip@example.org'),
                           sample_email('topic', 'Риски на утро', category='отчёт')])
    assert service.metrics()['mail_pending'] == 2


def test_http_adapters_with_offline_transports(settings):
    async def stt_example():
        def listen(request):
            assert request.url.host == 'api.deepgram.com' and request.url.params['language_hint'] == 'ru'
            assert request.headers['authorization'] == 'Token fake' and request.content == b'ogg'
            return httpx.Response(200, json={'results': {'channels': [{'alternatives': [{'transcript': ' План '}]}]}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(listen)) as client:
            return await Deepgram('fake', client)(b'ogg')

    assert run_async(stt_example()) == 'План'
    assert make_provider('codex').name == 'codex'
    provider = make_provider('compatible', {'MODEL_BASE_URL': 'http://local/v1', 'MODEL_NAME': 'model'})
    assert provider.url == 'http://local/v1/chat/completions'

    def model(request):
        payload = json.loads(request.content)
        assert payload['model'] == 'model' and request.headers['authorization'] == 'Bearer fake'
        assert 'Нестандартная тема' in payload['messages'][0]['content']
        return httpx.Response(200, json={'choices': [{'message': {
            'content': '{"action":"игнорировать","reason":"Демо","route":null}'}}]})

    with httpx.Client(transport=httpx.MockTransport(model)) as client:
        service = Service(settings, 'p01', clock=lambda: MORNING,
                          provider=CompatibleProvider('http://local/v1', 'model', 'fake', client))
        service.ingest(emails=[sample_email('model', 'Нестандартная тема')])
        assert service.metrics()['mail_autonomous'] == 1


def test_demo_replays_customer_data_without_network(customer_dataset, settings, capsys):
    demo = replace(settings, dataset=customer_dataset, demo=True)
    run_day(demo, pause=.005)
    output = capsys.readouterr().out
    assert '50% (40/80)' in output and 'план работ' in output and '1/2' in output
    assert Service(demo, 'p01').metrics()['protocols'] == 2


def test_customer_week_matches_web_dashboard(customer_dataset, settings, monkeypatch):
    def unexpected_calendar_delivery(*args, **kwargs):
        pytest.fail('Срез заказчика должен создавать только локальные события календаря')

    monkeypatch.setattr('assistant.demo_dayplan.send_invites', unexpected_calendar_delivery)
    monkeypatch.setattr('assistant.demo.sleep', lambda _: None)
    demo = replace(settings, dataset=customer_dataset, demo=True, managed_mail=True, confirm_expenses=True, mail_matrix=True)
    metrics = run_day(new_run(demo), replay_day=CUSTOMER_DEMO_DAY)
    # Настройки живого почтового дубля не должны менять фиксированный стенд.
    with demo.env_file.open('a', encoding='utf-8') as env:
        env.write('ASSISTANT_SEED_TO=seed@example.org\n')
    Path('.runtime').mkdir()
    Path('.runtime/seed_mail.json').write_text('["m001", "m003"]', encoding='utf-8')
    Path('.runtime/seed_quadrants.json').write_text('{"m001": 2, "m003": 4}', encoding='utf-8')
    assert run_day(new_run(demo), replay_day=CUSTOMER_DEMO_DAY) == metrics

    assert metrics['week_start'] == date(2026, 11, 23) and metrics['through'] == CUSTOMER_DEMO_DAY
    assert (metrics['mail_total'], metrics['mail_autonomous'], metrics['mail_pending'], metrics['mail_decided']) == (32, 6, 26, 0)
    assert metrics['minutes_counts'] == {'mail': 6, 'protocol': 2, 'plan': 0, 'meeting': 0}
    assert metrics['hours'] == .7 and metrics['reminders'] == 1 and metrics['protocol_seconds'] == 4
    service = Service(demo, 'p01', clock=lambda: MORNING)
    assert service.metrics() == metrics
    with service.database() as db:
        assert db.execute('SELECT count(*) FROM mail_items').fetchone()[0] == 80
    app = create_app(demo)

    async def scenario():
        bot = AsyncMock()
        await send_hours(bot, 123, service)
        text = bot.send_message.await_args.args[1]
        for expected in ('0,7 ч', '18,8% (6/32)', 'Делегированные встречи · 0 × 30 мин', 'Напоминания · 1'):
            assert expected in text

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://stand') as client:
            await client.post('/login', data={'token': 'demo-secret'})
            page = await client.get('/dashboard?profile=p01')
            assert page.status_code == 200
            for expected in ('23–27.11 (32 письма, 2 черновика протокола)', '0,7 ч', '18,8%', '6 из 32',
                             '6 писем × 2 мин', '2 черновика протокола × 15 мин', '0 доставленных планов × 10 мин',
                             '32 письма разобрано · 26 ждут решения', '12 задач открыто · 4 требуют внимания',
                             'Сохранено правок', 'Напоминания', '4 с (пауза сценария)', 'Письма разобраны · 15',
                             'В демо протоколы в Telegram не публикуются. Время измеряется на живой встрече.'):
                assert expected in page.text
            assert 'Письма разобраны · 63' not in page.text
            second = await client.get('/dashboard?profile=elena_savelieva')
            assert 'своих данных пока нет. Поручения Ивана здесь не видны.' in second.text

    run_async(scenario())
