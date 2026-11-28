import asyncio
from contextlib import nullcontext
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from telegram.constants import ChatType
from telegram.error import NetworkError
from telegram.ext import ApplicationHandlerStop
from test_integrations import run_async

from assistant.bot import TelegramUI, send_draft, send_task_notices
from assistant.caldav_calendar import CalDAVCalendar
from assistant.delivery import MailTransport, queue_event
from assistant.meeting_assignment_parse import Clarify, parse
from assistant.meeting_assignment_telegram import TelegramMeetingAssignments, drain
from assistant.meeting_assignments import MeetingAssignments
from assistant.meeting_protocol import Meeting, finalize
from assistant.meeting_services import Segment
from assistant.models import Organization, Person
from assistant.service import Service
from assistant.settings import Settings
from assistant.topics import Event, Workspace

ZONE = ZoneInfo('Europe/Moscow')
NOW = datetime(2026, 11, 27, 15, tzinfo=ZONE)
OWNER, GROUP, DIMA, OTHER_MEMBER = 101, -100123, 102, 104
DAY = date(2026, 11, 30)
ORG_DATASET = Path(__file__).resolve().parent / 'fixtures'
SPEECH = (
    'Дмитрию — проработать, какая локальная и какая российская модель нам подходит, он в моделях разбирается. '
    'Сергею — обзвонить партнёров, узнать как у них устроено. Павлу — расписать требования безопасности. '
    'Следующую встречу в понедельник, спросим, кто что узнал.'
)


@pytest.mark.parametrize(('utterance', 'at', 'first_task'), [
    (SPEECH, None, 'проработать, какая локальная и какая российская модель нам подходит'),
    ('Дима, сравни модели. Серёжа, обзвони партнёров. Паша, распиши требования. '
     'Давайте созвонимся в понедельник в 11:30.', time(11, 30), 'сравни модели'),
    ('Поручи Дмитрию Козлову сравнить модели и попроси Сергея Морозова обзвонить партнёров. '
     'Пусть Павел Егоров распишет требования. Встречаемся пн в одиннадцать.', time(11), 'сравнить модели'),
    ('Следующая встреча на понедельник в 11:00. Дмитрий Козлов: проверить модели до воскресенья. '
     'Сергей Морозов: узнать опыт партнёров. Павел Егоров: описать требования.', time(11), 'проверить модели'),
    ('Дмитрию сравнить модели, Сергею узнать у партнёров про внедрение, а Павлу расписать безопасность. '
     'Встречаемся в понедельник в 11.', time(11), 'сравнить модели'),
    ('В понедельник встреча в 11:15.\nДмитрию Козлову — подготовить сравнение к 29.11 в 17:00; '
     'p05 — узнать опыт партнёров; Павлу Егорову — сформулировать требования к следующей встрече.',
     time(11, 15), 'подготовить сравнение'),
])
def test_speech_variants(utterance, at, first_task, organization):
    request = parse(utterance, organization, 'p01', NOW)
    assert (request.day, request.at) == (DAY, at)
    assert [task.person.id for task in request.tasks] == ['p03', 'p05', 'p12']
    assert request.tasks[0].text == first_task
    if 'воскресенья' in utterance:
        assert request.tasks[0].due == datetime(2026, 11, 29, 18, tzinfo=ZONE)
    if '29.11' in utterance:
        assert request.tasks[0].due == datetime(2026, 11, 29, 17, tzinfo=ZONE)


def test_clarifies_one_field_and_preserves_other_tasks(organization):
    utterance = 'Диме — проверить модели. Насте — позвонить партнёрам. Встречаемся в понедельник вечером.'
    with pytest.raises(Clarify, match='Насте') as name:
        parse(utterance, organization, 'p01', NOW)
    corrected = name.value.apply(utterance, 'Сергей Морозов')
    with pytest.raises(Clarify, match='следующей встречи') as slot:
        parse(corrected, organization, 'p01', NOW)
    plan = parse(slot.value.apply(corrected, '18:30'), organization, 'p01', NOW)
    assert [task.person.id for task in plan.tasks] == ['p03', 'p05']
    assert (plan.day, plan.at) == (DAY, time(18, 30))

    org = Organization((*organization.people, Person('p98', 'Дмитрий Белых', 'Тест', 'коллега', 'p09')))
    with pytest.raises(Clarify, match='Дмитрий Козлов или Дмитрий Белых'):
        parse(SPEECH, org, 'p01', NOW)
    with pytest.raises(Clarify, match='Олегу'):
        parse('Поручи Дмитрию сравнить модели и Олегу узнать детали. Встречаемся пн в 11.', organization, 'p01', NOW)
    with pytest.raises(Clarify, match='поручения'):
        parse('Павлу — описать требования к вечеру. Встречаемся пн в 11.', organization, 'p01', NOW)


class FakeBot:
    def __init__(self):
        self.messages = []
        self.fail_text = None

    async def get_me(self):
        return SimpleNamespace(username='assistant_test_bot')

    async def send_message(self, chat_id, text, **kwargs):
        if self.fail_text and self.fail_text in text:
            raise NetworkError('test retry')
        message = SimpleNamespace(chat=chat_id, text=text, message_id=len(self.messages) + 1, **kwargs)
        self.messages.append(message)
        return message

    def find(self, text, *, chat=None):
        return [m for m in self.messages if text in m.text and (chat is None or chat == m.chat)]


class FakeQuery:
    def __init__(self, data):
        self.data = data
        self.answers = []

    async def answer(self, *args, **kwargs):
        self.answers.append((args, kwargs))

    async def edit_message_reply_markup(self, **kwargs):
        pass


def update(bot, *, sender, chat, thread=None, text='', voice=None, quoted=None, callback=None):
    message = SimpleNamespace(text=text, voice=voice, message_thread_id=thread,
                              reply_to_message=quoted, message_id=len(bot.messages) + 1000)
    return SimpleNamespace(effective_message=message, effective_user=SimpleNamespace(id=sender, is_bot=False),
                           effective_chat=SimpleNamespace(id=chat, type=ChatType.PRIVATE if chat > 0 else ChatType.SUPERGROUP),
                           callback_query=FakeQuery(callback) if callback else None)


def button(message, label):
    return next(b.callback_data for row in message.reply_markup.inline_keyboard for b in row if label in b.text)


async def handled(call):
    with pytest.raises(ApplicationHandlerStop):
        await call


def fixture_settings(tmp_path):
    config = tmp_path / 'test.env'
    config.write_text(f'TELEGRAM_CHATS={{"{OWNER}":"p01"}}\nMODEL_PROVIDER=rules\n')
    return Settings(env_file=config, state=tmp_path / 'state', profiles=Path('profiles'),
                    dataset=ORG_DATASET, topic_owner=OWNER, meeting_output=tmp_path / 'meetings', managed_mail=True)


def stage_outbox(service):
    title = 'Внедрение ИИ-агентов'
    meeting = Meeting('p01', title, NOW.date().isoformat(), leader_absent=True)
    folder = meeting.save_transcript(service.settings.meeting_output, [Segment(1, 0, 3, 'Запускаем внедрение.')],
                                     error=None, ended_at=NOW - timedelta(minutes=1))
    finalize(folder, draft_builder=lambda _: {
        'summary': 'Полномасштабное внедрение ИИ-агентов во всей компании.',
        'agreements': [{'text': 'Запустить внедрение во всей компании.', 'sources': [1]}],
        'tasks': [{'text': 'Проверить локальную и российскую модель', 'sources': [1],
                   'owner': 'Дмитрий Козлов', 'due': None}],
        'open_questions': [{'text': 'Какую модель взять и как внедрять безопасно?', 'sources': [1]}],
        'risks': [], 'followups': [],
    })
    service.import_meeting_outbox(service.settings.meeting_output)
    return service.drafts(unannounced=True)[0]


@pytest.mark.parametrize('voice_input', [True, False])
def test_telegram_protocol_voice_or_text_to_escalation(tmp_path, monkeypatch, voice_input):
    settings = fixture_settings(tmp_path)
    clock = SimpleNamespace(now=NOW)
    service = Service(settings, 'p01', clock=lambda: clock.now)
    monkeypatch.setattr('assistant.meeting_assignment_telegram.Service', lambda *args: service)
    workspace = Workspace(GROUP, {'mail': 1, 'meetings': 2, 'day_plan': 3, 'tasks': 4, 'assistant': 5, 'team': 6})
    bot, heard, emails = FakeBot(), [], []
    transport = MailTransport('smtp.test', 465, 'ivan@example.test', '', '',
                              {'p05@company.example': 'sergey@example.test'})
    smtp = SimpleNamespace(send_message=lambda email, **kwargs: emails.append((email, kwargs)))
    monkeypatch.setattr(MailTransport, 'connect', lambda _: nullcontext(smtp))
    monkeypatch.setattr(service, 'mail_transport', lambda: transport)
    context = SimpleNamespace(bot=bot, chat_data={})

    async def transcribe(data):
        heard.append(data)
        return SPEECH

    async def get_file():
        async def download():
            return bytearray(b'ogg test data')
        return SimpleNamespace(download_as_bytearray=download)

    ui = TelegramUI(settings, transcribe, providers=(), workspace=workspace)

    async def current(_):
        return service

    ui.service = current
    handler = TelegramMeetingAssignments(ui)
    flow = MeetingAssignments(service)

    async def bind(selector, user):
        await handled(handler.command(update(bot, sender=OWNER, chat=OWNER, text=f'/tasklink {selector}'), context))
        token = bot.messages[-1].text.split('?start=')[1]
        await handled(handler.command(update(bot, sender=user, chat=user, text=f'/start {token}'), context))
        assert 'Вы вошли как' in bot.messages[-1].text
        return token

    async def scenario():
        token = await bind('p03', DIMA)
        await handled(handler.command(update(bot, sender=111, chat=111, text=f'/start {token}'), context))
        assert 'уже использована' in bot.messages[-1].text
        draft = stage_outbox(service)
        target = workspace.destination(Event.PROTOCOL_APPROVAL)
        await send_draft(bot, target, service, draft)
        protocol = bot.messages[-1]
        assert 'Иван, на встрече без вас' in protocol.text
        assert 'Ждут вашего решения' in protocol.text and 'Предложенные поручения' in protocol.text
        assert button(protocol, 'Раздать поручения')
        assert 'Протокол утверждён' in service.approve_protocol(draft.id, draft.revision)
        assert flow.pending() == () and not list(service.directory.glob('calendar/*.ics'))
        with service.registry() as registry:
            assert registry.assignments() == ()

        voice = SimpleNamespace(file_size=4, get_file=get_file) if voice_input else None
        await handled(handler.message(update(bot, sender=OWNER, chat=GROUP, thread=2, quoted=protocol,
                                             text=None if voice else SPEECH, voice=voice), context))
        assert heard == ([b'ogg test data'] if voice_input else [])
        card = bot.messages[-1]
        assert card.chat == GROUP and card.message_thread_id == 2
        assert all(name in card.text for name in ('Дмитрий Козлов', 'Сергей Морозов', 'Павел Егоров'))
        assert 'Контроль ответов · пт 27.11, 18:00' in card.text
        assert len(card.reply_markup.inline_keyboard[0]) == 2
        send = button(card, 'Отправить всё')
        invalid = update(bot, sender=DIMA, chat=GROUP, thread=2, callback=send)
        await handled(handler.callback(invalid, context))
        assert invalid.callback_query.answers[-1][1]['show_alert']
        assert flow.pending() == ()

        bot.fail_text = 'Павел, привет.'
        approval = update(bot, sender=OWNER, chat=GROUP, thread=2, callback=send)
        await handled(handler.callback(approval, context))
        assert len(bot.find('Дима, привет.', chat=DIMA)) == 1
        assert len(bot.find('Серёжа, привет.', chat=GROUP)) == 1
        assert not bot.find('Поручения и приглашения отправлены')
        with service.database() as db:
            kinds = [row[0] for row in db.execute('SELECT kind FROM artifacts ORDER BY key')]
        assert kinds.count('followup') == 2 and kinds.count('voice_assignment') == 1
        assert not emails
        with service.registry() as registry:
            assert len(registry.assignments()) == 3
        events = '\n'.join(p.read_text() for p in (service.directory / 'calendar').glob('*.ics'))
        assert all(f'ATTENDEE;RSVP=TRUE:mailto:{p}@company.example' in events for p in ('p03', 'p05', 'p12'))
        assert 'DTSTART:20261130T080000Z' in events and 'DTSTART:20261127T150000Z' in events

        bot.fail_text = None
        await drain(bot, service, workspace=workspace)
        pavel, = bot.find('Кому · Павел Егоров', chat=GROUP)
        assert pavel.message_thread_id == 6
        service.flush_mail(transport)
        (email, envelope), = emails
        assert envelope['to_addrs'] == ['sergey@example.test'] and 'Серёжа, привет.' in email.get_content()
        assert len(bot.find('Поручения и приглашения отправлены', chat=GROUP)) == 1
        await handled(handler.callback(approval, context))
        assert len(bot.find('Дима, привет.')) == 1 and len(bot.find('Павел, привет.')) == 1

        assignment, = bot.find('Дима, привет.', chat=DIMA)
        wrong = update(bot, sender=OTHER_MEMBER, chat=DIMA, text='Подмена', quoted=assignment)
        await handler.message(wrong, context)
        await handled(handler.message(update(bot, sender=DIMA, chat=DIMA, text='Сравнение готово',
                                             quoted=assignment), context))
        fallback, = bot.find('Кому · Сергей Морозов', chat=GROUP)
        assert fallback.message_thread_id == 6
        await handler.message(update(bot, sender=OTHER_MEMBER, chat=GROUP, thread=4,
                                     text='Подмена из другой темы', quoted=fallback), context)
        await handled(handler.message(update(bot, sender=DIMA, chat=GROUP, thread=6,
                                             text='Без ответа на сообщение'), context))
        assert 'Ответьте на сообщение' in bot.messages[-1].text
        await handled(handler.message(update(bot, sender=DIMA, chat=GROUP, thread=6,
                                             text='Партнёры ответили', quoted=fallback), context))
        with service.database() as db:
            assert not db.execute("SELECT 1 FROM voice_people WHERE person IN ('p05', 'p12')").fetchone()
            assert [tuple(row) for row in db.execute(
                'SELECT task_id, assignee FROM followup_tasks ORDER BY task_id'
            )] == [(f'voice-task:{draft.id}:{i}', person) for i, person in enumerate(('p03', 'p05', 'p12'), 1)]
        clock.now = NOW.replace(hour=18)
        await send_task_notices(bot, workspace.destination(Event.REMINDER), service, owner=OWNER, workspace=workspace)
        assert bot.find('Сравнение готово', chat=OWNER) and bot.find('Партнёры ответили', chat=OWNER)
        reminder, = bot.find('жду ответ по', chat=GROUP)
        assert reminder.message_thread_id == 6 and 'Кому · Павел Егоров' in reminder.text
        assert 'требования безопасности' in reminder.text
        assert not bot.find('жду ответ по', chat=DIMA)
        await send_task_notices(bot, workspace.destination(Event.REMINDER), service, owner=OWNER, workspace=workspace)
        assert len(bot.find('жду ответ по')) == 1
        clock.now += timedelta(hours=2)
        await send_task_notices(bot, workspace.destination(Event.REMINDER), service, owner=OWNER, workspace=workspace)
        escalation, = bot.find('Эскалация', chat=OWNER)
        assert 'Павел' in escalation.text and 'ответа нет' in escalation.text

    run_async(asyncio.wait_for(scenario(), 5))


def test_protection_rechecked_and_mandatory_approval_visible(tmp_path):
    service = Service(fixture_settings(tmp_path), 'p01', clock=lambda: NOW)
    flow = MeetingAssignments(service)
    draft = stage_outbox(service)
    monday = datetime.combine(DAY, time(11), ZONE)
    with service.database() as db, db:
        queue_event(db, 'test-protected', '1:1 с коллегой', monday, monday + timedelta(minutes=30),
                    NOW, 'protected')
    text = 'Дмитрию — утвердить бюджет. Встречаемся в понедельник в 11:00.'
    plan = flow.save(draft.id, draft.revision, text)  # занято → ближайшее свободное, без вопроса
    assert plan.start == monday + timedelta(minutes=30)
    assert 'Денежные решения' in plan.render(service.profile.name)
    assert flow.pending() == ()
    with service.database() as db, db:
        queue_event(db, 'test-protected-2', 'Стратегия', plan.start, plan.start + timedelta(minutes=30),
                    NOW, 'protected')
    with pytest.raises(ValueError, match='Календарь изменился'):
        flow.confirm(draft.id, plan.revision, report_chat=OWNER, report_thread=0, task_chat=GROUP, task_thread=4)
    assert flow.pending() == ()



def test_caldav_invitation_and_revised_plan(tmp_path, monkeypatch):
    service = Service(fixture_settings(tmp_path), 'p01', clock=lambda: NOW)
    calendar = CalDAVCalendar('https://calendar.test/', 'ivan@example.test', 'unused')
    organizer = calendar.user
    monkeypatch.setattr(service, '_calendar', lambda: calendar)
    transport = MailTransport('smtp.test', 465, organizer, '', '',
                              {'p03@company.example': 'dmitry@example.test', 'p12@company.example': 'pavel@example.test'})
    monkeypatch.setattr(service, 'mail_transport', lambda: transport)
    monkeypatch.setattr(CalDAVCalendar, 'events', lambda *args: ())
    monkeypatch.setattr(CalDAVCalendar, '_connection', lambda _: nullcontext(None))
    monkeypatch.setattr(CalDAVCalendar, '_collections', lambda *args: ('https://calendar.test/ivan/',))
    requests = []

    def request(self, client, method, url, payload, **headers):
        requests.append((method, url, payload))
        return SimpleNamespace(status_code=201, raise_for_status=lambda: None)

    monkeypatch.setattr(CalDAVCalendar, '_request', request)
    flow = MeetingAssignments(service)
    draft = stage_outbox(service)
    old = flow.save(draft.id, draft.revision, 'Дмитрию — проверить модели. Встречаемся пн в 11:00.')
    new = flow.save(draft.id, draft.revision, 'Дмитрию — проверить модели. Павлу — описать риски. '
                    'Встречаемся пн в 11:30.')
    targets = dict(report_chat=OWNER, report_thread=0, task_chat=GROUP, task_thread=4)
    with pytest.raises(ValueError, match='Карточка уже изменилась'):
        flow.confirm(draft.id, old.revision, **targets)
    assert not requests
    flow.confirm(draft.id, new.revision, **targets)
    service.flush_calendar()
    service.flush_calendar()
    assert len(requests) == 2 and all(method == 'PUT' for method, _, _ in requests)
    invite, = [payload for _, _, payload in requests if b'ATTENDEE' in payload]
    assert b'ORGANIZER:mailto:ivan@example.test' in invite
    assert b'ATTENDEE;RSVP=TRUE:mailto:dmitry@example.test' in invite
    assert b'ATTENDEE;RSVP=TRUE:mailto:pavel@example.test' in invite
    assert b'DTSTART:20261130T083000Z' in invite


def test_no_smtp_mapping_keeps_copies_local_and_allows_calendar(tmp_path, monkeypatch):
    settings = fixture_settings(tmp_path)
    with settings.env_file.open('a') as config:
        config.write('ASSISTANT_SMTP_HOST=smtp.test\nASSISTANT_SMTP_FROM=ivan@example.test\n')
    service = Service(settings, 'p01', clock=lambda: NOW)
    calendar = CalDAVCalendar('https://calendar.test/', 'ivan@example.test', 'unused')
    monkeypatch.setattr(service, '_calendar', lambda: calendar)
    monkeypatch.setattr(CalDAVCalendar, 'events', lambda *args: ())
    assert service.mail_transport() is None
    flow = MeetingAssignments(service)
    draft = stage_outbox(service)
    plan = flow.save(draft.id, draft.revision, 'Павлу — описать риски. Встречаемся пн в 11:30.')
    flow.confirm(draft.id, plan.revision, report_chat=OWNER, report_thread=0, task_chat=GROUP, task_thread=6)
    row, = flow.pending()
    flow.delivered(row['task'], GROUP, 21, fallback=True)
    assert not flow.pending()
    assert len(list(service.directory.glob('calendar/*.ics'))) == 2
    assert len(list(service.directory.glob('outbox/*.eml'))) == 1
