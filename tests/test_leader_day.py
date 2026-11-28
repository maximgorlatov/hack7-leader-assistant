from __future__ import annotations

import csv
import json
import shutil
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from html import escape
from itertools import count
from pathlib import Path
from unittest.mock import AsyncMock
from xml.etree.ElementTree import fromstring
from zoneinfo import ZoneInfo

import pytest
from telegram import Update
from telegram.error import NetworkError
from telegram.request import HTTPXRequest

from assistant import agent, bot as telegram, meeting_protocol
from assistant.delivery import MailTransport
from assistant.meeting_promises import answer_meeting_request
from assistant.meeting_services import Segment
from assistant.models import Email
from assistant.morning import telegram_visible_text
from assistant.protocols import parse_protocol
from assistant.providers import ProviderError
from assistant.service import Service
from assistant.settings import Settings
from assistant.topics import Workspace
from test_integrations import run_async

DAY = datetime(2026, 12, 8, 8, 30, tzinfo=ZoneInfo('Europe/Moscow'))
OWNER = 100000001
GROUP = -1000000000002
RECIPIENTS = ('p04@company.example', 'p07@company.example')
GROUP_CHAT = {'id': GROUP, 'type': 'supergroup', 'is_forum': True, 'title': 'ИИ-помощник'}
ME = {'id': 12345, 'is_bot': True, 'first_name': 'Помощник', 'username': 'demo_leader_bot'}


def user(user_id=OWNER):
    return {'id': user_id, 'is_bot': False, 'first_name': 'Максим'}


class FakeTelegram:
    def __init__(self):
        self.calls = []
        self.messages = {}
        self.sequence = count(1)
        self.fail = None

    async def request(self, url, method, request_data=None, **kwargs):
        action = url.rsplit('/', 1)[1]
        data = request_data.parameters if request_data else {}
        self.calls.append((action, data))
        if self.fail and self.fail(action, data):
            self.fail = None
            raise NetworkError('Тестовый сбой Telegram')
        result = True
        if action == 'voice-fixture.ogg':
            return 200, b'fixture voice'
        if action == 'getMe':
            result = ME
        elif action == 'getFile':
            result = {'file_id': data['file_id'], 'file_unique_id': 'voice', 'file_path': 'voice-fixture.ogg'}
        elif action == 'deleteMessage':
            self.messages.pop(int(data['message_id']), None)
        elif action in {'sendMessage', 'editMessageText'}:
            chat_id, text = int(data['chat_id']), data['text']
            if data.get('parse_mode') == 'HTML':
                fromstring('<message>' + text.replace('<blockquote expandable>', '<blockquote expandable="">')
                           + '</message>')
                text = telegram_visible_text(text)
            assert 0 < len(text.encode('utf-16-le')) // 2 <= 4096
            markup = data.get('reply_markup')
            if action == 'sendMessage':
                message_id = next(self.sequence)
                chat = GROUP_CHAT if chat_id == GROUP else {'id': chat_id, 'type': 'private'}
                result = dict(message_id=message_id, chat=chat, text=text, date=1, **{'from': ME})
                if chat_id == GROUP:
                    assert data['message_thread_id'] in {2, 3, 4, 5, 6}
                    result.update(message_thread_id=data['message_thread_id'], is_topic_message=True)
            else:
                message_id = data['message_id']
                result = dict(self.messages[message_id], text=text)
            if markup and markup.get('inline_keyboard'):
                result['reply_markup'] = markup
            else:
                result.pop('reply_markup', None)
            self.messages[message_id] = result
        return 200, json.dumps({'ok': True, 'result': result}).encode()

    def find(self, text, thread, *, button=None):
        for message in reversed(tuple(self.messages.values())):
            if text in message['text'] and message.get('message_thread_id') == thread:
                if button is None or self.button(message, button):
                    return message
        seen = [m['text'][:80] for m in self.messages.values() if m.get('message_thread_id') == thread]
        raise AssertionError(f'Нет сообщения {text!r} в теме {thread}: {seen}')

    def button(self, message, prefix):
        return next((item['callback_data'] for row in message.get('reply_markup', {}).get('inline_keyboard', ())
                     for item in row if item['callback_data'].startswith(prefix)), None)

    async def press(self, app, message, prefix, *, user_id=OWNER):
        data = self.button(message, prefix)
        assert data
        update = Update.de_json({'update_id': next(self.sequence), 'callback_query': {
            'id': str(next(self.sequence)), 'from': user(user_id), 'chat_instance': 'forum',
            'message': message, 'data': data,
        }}, app.bot)
        await app.process_update(update)

    async def say(self, app, thread, text, *, user_id=OWNER, chat=None, reply=None, voice=False):
        chat = chat or GROUP_CHAT
        message = {'message_id': next(self.sequence), 'chat': chat, 'from': user(user_id), 'date': 1, 'text': text}
        if voice:
            del message['text']
            message['voice'] = {'file_id': 'voice', 'file_unique_id': 'voice', 'duration': 1, 'file_size': 12}
        if thread is not None:
            message.update(message_thread_id=thread, is_topic_message=True)
        if reply:
            message['reply_to_message'] = reply
        if text and text.startswith('/'):
            command = text.partition(' ')[0]
            message['entities'] = [{'offset': 0, 'length': len(command), 'type': 'bot_command'}]
        update = Update.de_json({'update_id': next(self.sequence), 'message': message}, app.bot)
        await app.process_update(update)

    def thread_messages(self, thread):
        return [message for message in self.messages.values() if message.get('message_thread_id') == thread]


@pytest.fixture
def config(tmp_path, org_dataset):
    dataset = tmp_path / 'dataset'
    dataset.mkdir()
    shutil.copyfile(org_dataset / 'org_structure.csv', dataset / 'org_structure.csv')
    env = tmp_path / 'bot-test.env'
    env.write_text('MODEL_PROVIDER=rules\nTELEGRAM_BOT_TOKEN=12345:fake\n'
                   f'TELEGRAM_CHATS={{"{OWNER}":"p01","456":"elena_savelieva"}}\n', encoding='utf-8')
    topics = tmp_path / 'topics_group.json'
    topics.write_text(json.dumps({'chat_id': GROUP, 'topics': {
        '☀️ План на день': 2, '📬 Почта': 3, '🎥 Встречи': 4, '📋 Поручения и контроль': 5, '💬 Помощник': 6,
    }}, ensure_ascii=False), encoding='utf-8')
    return Settings(env_file=env, profiles=Path('profiles').absolute(), state=tmp_path / 'state', dataset=dataset,
                    topics=topics, meeting_output=tmp_path / 'recordings', managed_mail=True)


def mail(index, **fields):
    item = Email(f'row-{index}', DAY - timedelta(minutes=1), 'Анна Волкова', 'p04@company.example', 'коллега',
                 'p01@company.example', f'Подготовка расчёта {index}', 'Проверьте расчёт.', 'продажи')
    return replace(item, **fields)


def populate_mail(settings, items):
    rows = [asdict(item) for item in items]
    with (settings.dataset / 'inbox.csv').open('w', encoding='utf-8', newline='') as output:
        writer = csv.DictWriter(output, fieldnames=Email.__dataclass_fields__)
        writer.writeheader()
        writer.writerows(rows)


def train(service, size=10):
    for i in range(size):
        item = mail(i)
        assert service.ingest(emails=[item]) == 1
        pending = service.telegram_mail_actions()
        ((record_id, received, _, _, proposal),) = pending
        assert received.id == item.id and proposal
        assert 'Поручил' in service.resolve_mail(record_id, 'approve')


def add_calendar(config):
    lines = ['BEGIN:VCALENDAR', 'VERSION:2.0']
    for i in range(30):
        summary = f'Обсуждение {i} ' + 'отчёта и плана работ ' * 7
        lines.extend(('BEGIN:VEVENT', f'UID:meeting-{i}@demo.invalid', 'DTSTART:20261208T070000Z',
                      'DTEND:20261208T073000Z', f'SUMMARY:{summary}', 'END:VEVENT'))
    lines.append('END:VCALENDAR')
    (config.dataset / 'calendar.ics').write_text('\n'.join(lines), encoding='utf-8')


def make_recording(config, monkeypatch, *, title='Встреча <SMB>'):
    long_text = 'Разобрали A & B, не потеряйте <план>. ' * 175
    notes = {
        'summary': long_text,
        'agreements': [{'text': 'Сверить данные', 'sources': [1]}],
        'tasks': [{'text': 'Подготовить отчёт по витрине', 'owner': 'Анна Волкова', 'due': '2026-12-09', 'sources': [1]}],
        'open_questions': [], 'risks': [],
        'followups': [{'title': 'Сверка витрины', 'start': '2026-12-09T11:00:00+03:00',
                       'end': '2026-12-09T11:30:00+03:00', 'sources': [1]}],
    }
    monkeypatch.setattr(meeting_protocol, 'draft_protocol', lambda _, **kwargs: notes)
    meeting = meeting_protocol.Meeting('p01', title, DAY.date().isoformat(), RECIPIENTS, config.demo)
    folder = meeting.save_transcript(config.meeting_output, [Segment(1, 0, 3, 'Анна подготовит отчёт к завтра.')],
                                     error=None, ended_at=DAY + timedelta(hours=2, minutes=30))
    meeting_protocol.finalize(folder)
    return folder


def test_leader_day_through_telegram_application(config, monkeypatch):
    now = DAY
    service = Service(config, 'p01', clock=lambda: now)
    train(service)
    add_calendar(config)
    routine = mail(20)
    restricted = mail(21, subject='Согласование отпуска <HR>', body='Согласуйте отпуск & замену.', category='кадры')
    populate_mail(config, [routine, restricted])

    fake = FakeTelegram()

    async def request(_request, *args, **kwargs):
        return await fake.request(*args, **kwargs)

    def service_factory(settings, profile, **options):
        options.setdefault('clock', lambda: now)
        return Service(settings, profile, **options)

    def model(svc, question, _, *, agent: agent.AgentOptions):
        if question == 'Проверка сбоя':
            raise ProviderError('Тестовый сбой Claude')
        if question == 'Длинный ответ':
            return agent_module.AgentReply(f'<b>{escape("😀 <данные> & " * 550)}</b>', html=True)
        proposals, rejected = agent_module._stage_turn(svc, question, 'Готово',
                                                       [{'kind': 'task', 'body': 'Сверить карточки'}], agent.source)
        assert not rejected
        return agent_module.AgentReply('Есть предложение', proposals=proposals)

    agent_module = agent
    monkeypatch.setattr(HTTPXRequest, 'do_request', request)
    monkeypatch.setattr(telegram, 'Service', service_factory)
    monkeypatch.setattr(agent, 'answer_question', model)
    workspace = Workspace.load(config.topics)
    workspace.plan_path = config.state / f'telegram-plan-{GROUP}.json'
    smtp_messages = []
    transport = MailTransport('fake.test', 465, 'demo@example.org', '', '',
                              {address: f'leader+i{i}@example.org' for i, address in enumerate(
                                  (*RECIPIENTS, 'p02@company.example', 'p01@company.example'),
                              )})

    class SMTP:
        def __init__(self, **options):
            assert options['host'] == 'fake.test'

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def send_message(self, message, *, from_addr, to_addrs):
            assert from_addr == 'demo@example.org' == message['From']
            assert to_addrs == [message['To']]
            smtp_messages.append(message)

    monkeypatch.setattr('assistant.delivery.smtplib.SMTP_SSL', SMTP)
    app = telegram.build_application(config, AsyncMock())

    async def tick():
        await telegram.tick_chat(app.bot, config, OWNER, 'p01', now, workspace=workspace, transport=transport)

    async def scenario():
        nonlocal now
        await app.initialize()
        try:
            await tick()
            plan = fake.find('План на', 2, button='d:expand:')
            summary = fake.find('Сегодня', 3, button='l:open:')
            pinned = {data['message_id'] for action, data in fake.calls if action == 'pinChatMessage'}
            assert pinned == {plan['message_id'], summary['message_id']}
            assert len(fake.thread_messages(3)) == 1
            assert len([msg for msg in smtp_messages if 'расчёта 20' in msg['Subject']]) == 1

            await fake.press(app, plan, 'd:expand:')
            assert len(fake.thread_messages(2)) > 2
            await fake.press(app, summary, 'l:open:')
            protected = fake.find(restricted.subject, 3, button='m:approve:')
            queue_id = protected['message_id']
            await fake.press(app, protected, 'm:approve:', user_id=456)
            assert 'Согласование отпуска' in fake.messages[queue_id]['text']
            await fake.press(app, protected, 'm:approve:')
            assert 'Очередь разобрана' in fake.messages[queue_id]['text']
            await fake.press(app, fake.messages[summary['message_id']], 'l:show:auto:')
            autopilot = fake.find('расчёта 20', 3, button='l:review:')
            await fake.press(app, autopilot, 'l:review:')
            assert service.autonomy_rules()[0].confirmations == 10
            assert service.autonomy_rules()[0].review_required

            populate_mail(config, [routine, restricted, mail(22)])
            await tick()
            assert len(fake.thread_messages(3)) == 2
            await fake.press(app, fake.messages[summary['message_id']], 'l:open:')
            check = fake.find('расчёта 22', 3, button='m:edit:')
            assert check['message_id'] == queue_id
            await fake.press(app, check, 'm:edit:')
            prompt = fake.find('Напиши или скажи голосом', 3)
            assert prompt['message_id'] == check['message_id']
            await fake.say(app, 6, 'Что сделать?')
            assistant = fake.find('Создать личную задачу', 6, button='agent:confirm:')
            await fake.press(app, assistant, 'agent:confirm:')
            fake.find('Личная задача внесена в реестр', 6)
            await fake.say(app, 3, 'Здравствуйте! Сверьте формулу без вложений.', reply=prompt)
            revised = fake.find('версия 2', 3, button='m:approve:')
            assert revised['message_id'] == queue_id
            await fake.press(app, revised, 'm:approve:')
            await fake.press(app, fake.messages[queue_id], 'm:no:')
            assert service.autonomy_rules()[0].confirmations == 10
            assert service.autonomy_rules()[0].review_required

            populate_mail(config, [routine, restricted, mail(22), mail(23)])
            await tick()
            await fake.press(app, fake.messages[summary['message_id']], 'l:open:')
            check = fake.find('расчёта 23', 3, button='m:approve:')
            await fake.press(app, check, 'm:approve:')
            assert service.autonomy_rules()[0].automatic
            populate_mail(config, [routine, restricted, mail(22), mail(23), mail(24)])
            await tick()
            fake.find('расчёта 24', 3, button='l:review:')
            assert len([data for action, data in fake.calls if action == 'pinChatMessage']) == 2
            assert any(action == 'editMessageText' and data['message_id'] == plan['message_id']
                       for action, data in fake.calls)

            now = DAY + timedelta(hours=3)
            folder = make_recording(config, monkeypatch)
            assert answer_meeting_request(service, folder.name, 'пообещай клиенту запуск завтра') == 'Уточню у руководителя.'
            await tick()
            question = fake.find('пообещай клиенту запуск', 4, button='q:ack:')
            await fake.press(app, question, 'q:ack:')
            fake.find('отмечен как рассмотренный', 4)
            assert not service.meeting_updates()

            protocol = fake.find('Сверка витрины', 4, button='p:approve:')
            fake.find('Встреча <SMB>', 4)
            assert len(fake.thread_messages(4)) >= 4
            assert not any('Протокол' in message['Subject'] for message in smtp_messages)
            await fake.press(app, protocol, 'p:edit:')
            prompt = fake.find('Отправьте исправленный протокол', 4)
            await fake.say(app, 4, 'Подготовить отчёт по витрине => Проверить отчёт по витрине', reply=prompt)
            corrected = fake.find('Сверка витрины', 4, button='p:approve:')
            assert corrected['message_id'] != protocol['message_id']
            await fake.press(app, corrected, 'p:approve:')
            fake.find('Протокол утверждён', 4)
            assert len(list((service.directory / 'calendar').glob('*.ics'))) >= 1
            await tick()
            assert sum('Протокол' in message['Subject'] for message in smtp_messages) == 2
            task = fake.find('Проверить отчёт по витрине', 5, button='t:close:')
            with service.registry() as registry:
                assert any('Проверить отчёт по витрине' in item.title and item.active for item in registry.assignments())

            now = now.replace(hour=18)
            await tick()
            reminder = fake.find('Проверить отчёт по витрине', 5, button='f:close:')
            assert 'ответ' in reminder['text'].casefold() or 'статус' in reminder['text'].casefold()
            now += timedelta(hours=2, minutes=1)
            await tick()
            escalation = fake.find('ответа нет', 5, button='f:close:')
            await fake.press(app, escalation, 'f:close:')
            fake.find('Контроль ответа остановлен', 5)
            await fake.press(app, task, 't:close:')
            fake.find('Поручение закрыто', 5)
            with service.registry() as registry:
                assert not next(item for item in registry.assignments() if 'Проверить отчёт' in item.title).active

            await fake.say(app, 4, 'Проверка сбоя')
            fake.find('Не удалось завершить запрос', 4)
            await fake.say(app, 4, 'Длинный ответ')
            assert sum('😀 <данные>' in m['text'] for m in fake.thread_messages(4)) >= 2
            await fake.say(app, None, '/profile', chat={'id': OWNER, 'type': 'private'})
            fake.find('Ваш профиль', None)
            before = len(fake.calls)
            await fake.say(app, 6, 'Чужое сообщение', user_id=456)
            await fake.say(app, 6, 'Неизвестный автор', user_id=654)
            await fake.say(app, 6, '/plan', chat={**GROUP_CHAT, 'id': GROUP - 1})
            await fake.say(app, 777, 'Сторонняя тема')
            assert len(fake.calls) == before
            assert sum('Протокол' in message['Subject'] for message in smtp_messages) == 2
        finally:
            await app.shutdown()

    run_async(scenario())


@pytest.mark.parametrize(('utterance', 'due'), [
    ('напомни о задаче «Проверить отчёт» до завтра', '2026-12-09'),
    ('напомни исполнителю про задачу Проверить отчёт к 10 декабря', '2026-12-10'),
    ('напомни о задаче Проверить отчёт до 11.12.2026', '2026-12-11'),
    ('напомни о задаче Проверить отчёт до 2026-12-12', '2026-12-12'),
    ('напомни о задаче Проверить отчёт до сегодня', '2026-12-08'),
    ('напомни о задаче Проверить отчёт до послезавтра', '2026-12-10'),
])
def test_avatar_commits_only_after_task_and_outgoing_reminder_are_saved(config, utterance, due):
    service = Service(config, 'p01', clock=lambda: DAY)
    with service.registry() as registry:
        registry.approve(parse_protocol('Проект\n## Поручения\n- [ ] Анна Волкова: Проверить отчёт; срок: 2026-12-13',
                                        'test/project', meeting_day=DAY.date()))
    when = datetime.fromisoformat(due).date()
    assert answer_meeting_request(service, 'meeting-1', utterance) == f'Напомню ответственному до {when:%d.%m.%Y}.'
    assert answer_meeting_request(service, 'meeting-1', utterance) == f'Напомню ответственному до {when:%d.%m.%Y}.'
    assert answer_meeting_request(service, 'meeting-1', 'какой срок у задачи Проверить отчёт?') == (
        'Срок по реестру — 13.12.2026.'
    )
    with service.registry() as registry:
        tasks = registry.assignments()
        assert len(tasks) == 2
        commitment = next(task for task in tasks if task.owner == 'p01')
        assert commitment.owner == 'p01' and commitment.deadline == (when, None) and commitment.active
        assert len(registry.outbox()) == 1
    with service.database() as db:
        reminder, = db.execute("SELECT recipient, subject FROM artifacts WHERE kind='meeting_promise'")
        assert tuple(reminder) == ('p04@company.example', 'Напоминание · Проверить отчёт')
    assert not service.meeting_updates()
    assert service.remind(when + timedelta(days=1)) >= 1


@pytest.mark.parametrize(('utterance', 'title', 'owner', 'profile_allows'), [
    ('уволь работника', 'Проверить отчёт', 'Анна Волкова', True),
    ('подтверди поставку клиенту к 11 декабря', 'Проверить отчёт', 'Анна Волкова', True),
    ('одобри бюджет на 1 000 000 ₽', 'Проверить отчёт', 'Анна Волкова', True),
    ('отправь поставщику проект договора', 'Проверить отчёт', 'Анна Волкова', True),
    ('напомни о задаче Неизвестная до завтра', 'Проверить отчёт', 'Анна Волкова', True),
    ('напомни о задаче Проверить отчёт до завтра', 'Проверить отчёт', 'Анна Волкова', False),
    ('напомни о задаче Проверить отчёт до завтра', 'Проверить отчёт', 'Неизвестное имя', True),
    ('напомни о задаче Проверить отчёт до завтра', 'Проверить отчёт', 'p01', True),
    ('напомни о задаче Проверить отчёт до 07.12', 'Проверить отчёт', 'Анна Волкова', True),
    ('напомни о задаче Проверить отчёт до 31.02', 'Проверить отчёт', 'Анна Волкова', True),
    ('напомни о задаче Проверить отчёт до позже', 'Проверить отчёт', 'Анна Волкова', True),
    ('напомни о задаче Сверить бюджет до завтра', 'Сверить бюджет', 'Анна Волкова', True),
    ('напомни о задаче Отчёт для клиента до завтра', 'Отчёт для клиента', 'Анна Волкова', True),
    ('напомни о задаче Перевести 250 000 ₽ до завтра', 'Перевести 250 000 ₽', 'Анна Волкова', True),
    ('напомни о задаче Обсудить кадры до завтра', 'Обсудить кадры', 'Анна Волкова', True),
    ('напомни о задаче Написать подрядчику до завтра', 'Написать подрядчику', 'Анна Волкова', True),
])
def test_avatar_escalates_out_of_scope_request_once(config, utterance, title, owner, profile_allows):
    service = Service(config, 'p01', clock=lambda: DAY)
    if not profile_allows:
        service.profile = replace(service.profile, meeting_promises=())
    with service.registry() as registry:
        registry.approve(parse_protocol(f'Проект\n## Поручения\n- [ ] {owner}: {title}; срок: 2026-12-13',
                                        'test/project', meeting_day=DAY.date()))
    first = answer_meeting_request(service, 'room', utterance)
    second = answer_meeting_request(service, 'room', utterance.upper())
    assert first == second == 'Уточню у руководителя.'
    (key, notice), = service.meeting_updates()
    assert utterance in notice
    with service.registry() as registry:
        assert len(registry.assignments()) == 1 and not registry.outbox()
    with service.database() as db:
        assert not db.execute("SELECT 1 FROM artifacts WHERE folder='outbox'").fetchone()
    service.mark_telegram_sent(key)
    assert not service.meeting_updates()


@pytest.mark.parametrize('changes', [
    {'category': 'клиенты'},
    {'category': 'кадры'},
    {'category': 'внешние'},
    {'category': 'бюджеты'},
    {'sender_role': 'клиент'},
    {'from_email': 'p04@outside.example'},
    {'body': 'Заключить договор с поставщиком'},
    {'body': 'Согласовать внутренние расходы на сумму 20 001 руб.'},
    {'body': 'Оплатить счёт $4000'},
])
def test_bot_retains_leader_control_even_when_action_is_trusted(config, changes):
    service = Service(config, 'p01', clock=lambda: DAY)
    service.profile = replace(service.profile, autonomy_threshold=1)
    train(service, size=1)
    before, = service.autonomy_rules()
    assert before.automatic
    protected = mail(101, **changes)
    assert service.ingest(emails=[protected]) == 1
    assert not service.pending_autonomy_reports()
    actions = service.telegram_mail_actions()
    assert len(actions) == 1 and actions[0][1].id == protected.id
    assert service.autonomy_rules() == (before,)


def test_send_failure_keeps_mail_queue_and_reuses_pinned_messages(config, monkeypatch):
    populate_mail(config, [mail(40, category='кадры', subject='Оффер нового сотрудника')])
    fake = FakeTelegram()

    async def request(_request, *args, **kwargs):
        return await fake.request(*args, **kwargs)

    monkeypatch.setattr(HTTPXRequest, 'do_request', request)
    app = telegram.build_application(config, AsyncMock())
    workspace = Workspace.load(config.topics)
    workspace.plan_path = config.state / f'telegram-plan-{GROUP}.json'

    async def scenario():
        await app.initialize()
        try:
            fake.fail = lambda action, data: action == 'sendMessage' and data.get('message_thread_id') == 3
            with pytest.raises(NetworkError, match='сбой'):
                await telegram.tick_chat(app.bot, config, OWNER, 'p01', DAY, workspace=workspace)
            pinned = fake.find('План на', 2)
            assert not fake.thread_messages(3)
            reloaded = Workspace.load(config.topics)
            reloaded.plan_path = workspace.plan_path
            await telegram.tick_chat(app.bot, config, OWNER, 'p01', DAY, workspace=reloaded)
            await telegram.tick_chat(app.bot, config, OWNER, 'p01', DAY, workspace=reloaded)
            assert fake.find('План на', 2)['message_id'] == pinned['message_id']
            assert len(fake.thread_messages(2)) == len(fake.thread_messages(3)) == 1
            assert sum(action == 'pinChatMessage' for action, _ in fake.calls) == 2
        finally:
            await app.shutdown()
    run_async(scenario())


def test_smtp_resumes_after_a_recipient_fails_without_resending_the_first(config, monkeypatch):
    import smtplib

    service = Service(config, 'p01', clock=lambda: DAY)
    protocol = service.stage_protocol('smtp-failure', '# Встреча\nПротокол.', DAY, (*RECIPIENTS, 'skip@unknown.test'))
    service.approve_protocol(protocol.id, protocol.revision)
    attempts = []

    class SMTP:
        def __init__(self, **_):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def send_message(self, message, *, from_addr, to_addrs):
            attempts.append((str(message['Message-ID']), to_addrs[0]))
            if len(attempts) == 2:
                raise smtplib.SMTPServerDisconnected('offline')

    monkeypatch.setattr('assistant.delivery.smtplib.SMTP_SSL', SMTP)
    transport = MailTransport('fake.test', 465, 'leader@example.org', '', '',
                              dict(zip(RECIPIENTS, ('first@example.org', 'second@example.org'), strict=True)))
    with pytest.raises(smtplib.SMTPServerDisconnected):
        service.flush_mail(transport)
    service.flush_mail(transport)
    service.flush_mail(transport)
    assert [target for _, target in attempts] == ['first@example.org', 'second@example.org', 'second@example.org']
    assert len({message_id for message_id, _ in attempts}) == 1


def test_autopilot_asks_once_for_a_batch_after_each_edit(config):
    service = Service(config, 'p01', clock=lambda: DAY)
    train(service)
    service.ingest(emails=[mail(30)])
    (execution, _), = service.pending_autonomy_reports()
    service.acknowledge_autonomy_report(execution)
    service.review_autopilot(execution)

    service.ingest(emails=[mail(31), mail(32), mail(33)])
    ((first, item, *_),) = service.telegram_mail_actions()
    assert item.id == 'row-31'
    service.mark_telegram_sent(f'mail:{first}')
    assert not service.telegram_mail_actions()

    service.resolve_mail(first, 'edit', 'Сверьте итог ещё раз.')
    ((second, item, *_),) = service.telegram_mail_actions()
    assert item.id == 'row-32'
    service.mark_telegram_sent(f'mail:{second}')
    assert not service.telegram_mail_actions()

    service.resolve_mail(second, 'approve')
    service.ingest(emails=[])
    assert not service.telegram_mail_actions()
    trust, = service.autonomy_rules()
    assert trust.automatic and trust.confirmations == 11
    (_, final_report), = service.pending_autonomy_reports()
    assert 'расчёта 33' in final_report


def test_recording_receives_pcm_even_after_recognition_stops(monkeypatch):
    from base64 import b64encode
    from assistant.meeting_services import Deepgram

    monkeypatch.delenv('DEEPGRAM_API_KEY', raising=False)
    stt = Deepgram(on_speech=lambda _: None, keyterms=[])
    packets = []
    stt.record = packets.append
    packet = b'\x01\x00' * 2048
    stt.feed(b64encode(packet).decode())
    assert packets == [packet] and stt.queue.empty()
    stt.closing = True
    stt.feed(b64encode(packet).decode())
    assert packets == [packet]


def test_avatar_writes_no_promise_if_outbound_reminder_cannot_be_queued(config, monkeypatch):
    from assistant import service as runtime

    service = Service(config, 'p01', clock=lambda: DAY)
    with service.registry() as registry:
        registry.approve(parse_protocol('Встреча\n## Поручения\n- [ ] Анна Волкова: Проверить отчёт',
                                        'test/project', meeting_day=DAY.date()))
    original = runtime.queue_mail

    def unavailable(db, key, kind, *args):
        if kind == 'meeting_promise':
            raise OSError('Нет доступа к очереди')
        original(db, key, kind, *args)

    utterance = 'напомни о задаче Проверить отчёт до завтра'
    with monkeypatch.context() as failure:
        failure.setattr(runtime, 'queue_mail', unavailable)
        with pytest.raises(OSError, match='Нет доступа к очереди'):
            answer_meeting_request(service, 'room', utterance)
        with service.registry() as registry:
            assert len(registry.assignments()) == 1 and not registry.outbox()
    assert answer_meeting_request(service, 'room', utterance).startswith('Напомню')
    with service.registry() as registry:
        assert len(registry.assignments()) == 2 and len(registry.outbox()) == 1


def test_smtp_closes_avatar_commitment_only_after_confirmed_delivery(config, monkeypatch):
    service = Service(config, 'p01', clock=lambda: DAY)
    with service.registry() as registry:
        registry.approve(parse_protocol('Встреча\n## Поручения\n- [ ] Анна Волкова: Проверить отчёт',
                                        'test/project', meeting_day=DAY.date()))
    assert answer_meeting_request(service, 'room', 'напомни о задаче Проверить отчёт до завтра').startswith('Напомню')
    sent = []

    class SMTP:
        def __init__(self, **_):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def send_message(self, message, **_):
            sent.append(message['Subject'])

    monkeypatch.setattr('assistant.delivery.smtplib.SMTP_SSL', SMTP)
    transport = MailTransport('fake.test', 465, 'leader@example.org', username='', password='',
                              recipients={'p04@company.example': 'test@example.org'})
    service.flush_mail(replace(transport, recipients={'p07@company.example': 'unrelated@example.org'}))
    with service.registry() as registry:
        assert next(task for task in registry.assignments() if task.owner == 'p01').active
    service.flush_mail(transport)
    service.flush_mail(transport)
    assert sent == ['Напоминание · Проверить отчёт']
    with service.registry() as registry:
        assert not next(task for task in registry.assignments() if task.owner == 'p01').active
