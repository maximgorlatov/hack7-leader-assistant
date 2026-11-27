"""Approval, calendar artifacts, identity bindings and follow-up for voice delegation."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, replace
from datetime import datetime, time, timedelta
from secrets import token_urlsafe
from typing import TYPE_CHECKING

from .calendar_protection import fixed_blocks, overlaps
from .delivery import materialize, queue_event, queue_mail
from .embeddings import HashEmbeddings
from .meeting_assignment_parse import Clarify, Request, parse
from .memory import Source
from .models import Email, Organization, Person, normalize
from .morning import Event
from .protocols import Mention, Protocol
from .registry import Registry
from .triage import Triage

if TYPE_CHECKING:
    from .service import Service

ABSENT_SOURCE = 'leader-absent:'
FOLLOWUP_PREFIX = 'voice-task:'
MEETING_TITLE = 'ИИ-агенты: кто что узнал'
CHECKPOINT_TITLE = 'Открытый вопрос: выбор модели ИИ'
_DURATION = timedelta(minutes=30)
_CHECK_DURATION = timedelta(minutes=15)
_WEEKDAYS = ('пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс')
_SHORT = {'дмитрий': 'Дима', 'сергей': 'Серёжа', 'павел': 'Павел'}


def _without_people(text: str, organization: Organization, owner: str) -> str:
    """Убрать из текста поручения упоминания других людей («с ИТ-директором Павлом Егоровым» → «с ИТ-директором»).

    Разбор поручений принимает каждое имя за исполнителя и спотыкается о второе имя в одной задаче.
    """
    owner_key = owner.casefold().replace('ё', 'е')
    words = text.split()
    drop: set[int] = set()
    for person in organization.people:
        if person.name.casefold().replace('ё', 'е') == owner_key:
            continue
        first, _, last = person.name.casefold().replace('ё', 'е').partition(' ')
        if len(last) < 5:
            continue
        for index, word in enumerate(words):
            plain = word.casefold().replace('ё', 'е').strip('.,;:()«»"')
            if plain.startswith(last[:5]):
                drop.add(index)
                before = words[index - 1].casefold().replace('ё', 'е') if index else ''
                if index and first[:3] and before.startswith(first[:3]):
                    drop.add(index - 1)
    if not drop:
        return text
    result = ' '.join(word for index, word in enumerate(words) if index not in drop)
    return re.sub(r'\s+([.,;])', r'\1', result).strip()


def personal_protocol(body: str, leader: str) -> str:
    first = leader.split()[0]
    lines = body.strip().splitlines()
    topic = lines[0][2:] if lines and lines[0].startswith('# ') else ''
    subject = f'«{topic}»' if topic else 'решения и следующие шаги'
    header = f'{first}, на встрече без вас обсуждали {subject}.'
    if lines and lines[0].startswith('# '):
        lines.insert(1, f'\n{header}')
    else:
        lines[:0] = [header, '']
    headings = {'Открытые вопросы': 'Ждут вашего решения', 'Поручения': 'Предложенные поручения',
                'Следующие встречи': 'Предложенные встречи'}
    return '\n'.join(f'## {headings.get(line[3:], line[3:])}' if line.startswith('## ') else line for line in lines)


def when(value: datetime) -> str:
    return f'{_WEEKDAYS[value.weekday()]} {value:%d.%m, %H:%M}'


def short_name(name: str) -> str:
    first = name.split()[0]
    return _SHORT.get(normalize(first), first)


@dataclass(frozen=True)
class Task:
    person: str
    name: str
    text: str
    due: datetime
    approval: str | None


@dataclass(frozen=True)
class Plan:
    protocol: int
    revision: int
    source_revision: int
    start: datetime
    check: datetime
    tasks: tuple[Task, ...]
    sent: bool = False

    @classmethod
    def from_row(cls, row):
        value = json.loads(row['payload'])
        value['tasks'] = tuple(Task(**{**item, 'due': datetime.fromisoformat(item['due'])}) for item in value['tasks'])
        for field in ('start', 'check'):
            value[field] = datetime.fromisoformat(value[field])
        return cls(**value, sent=bool(row['confirmed']))

    def render(self, leader: str) -> str:
        attendees = ', '.join(dict.fromkeys((leader, *(task.name for task in self.tasks))))
        lines = ['План поручений', '']
        for task in self.tasks:
            lines.append(f'• {task.name} — {task.text.rstrip(".")}. Срок — {when(task.due)}.')
            if task.approval:
                lines.append(f'  Требует вашего подтверждения. {task.approval}')
        lines.extend(('', f'Встреча · {MEETING_TITLE} · {when(self.start)}',
                      f'Участники · {attendees}', f'Контроль ответов · {when(self.check)}'))
        return '\n'.join(lines)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS voice_plans (
    protocol INTEGER PRIMARY KEY, payload TEXT NOT NULL, revision INTEGER NOT NULL,
    confirmed INTEGER NOT NULL DEFAULT 0, report_chat INTEGER, report_thread INTEGER,
    report_sent INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS voice_protocol_messages (
    chat INTEGER NOT NULL, thread INTEGER NOT NULL, message INTEGER NOT NULL, protocol INTEGER NOT NULL,
    PRIMARY KEY (chat, message)
);
CREATE TABLE IF NOT EXISTS voice_people (
    person TEXT PRIMARY KEY, telegram_chat_id INTEGER UNIQUE
);
CREATE TABLE IF NOT EXISTS voice_invites (
    digest TEXT PRIMARY KEY, person TEXT NOT NULL, expires TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS voice_deliveries (
    task TEXT PRIMARY KEY, protocol INTEGER NOT NULL, assignee TEXT NOT NULL, assignee_name TEXT NOT NULL,
    registry_task TEXT NOT NULL,
    text TEXT NOT NULL, address TEXT NOT NULL, topic_chat INTEGER NOT NULL, topic_thread INTEGER NOT NULL,
    delivered_chat INTEGER, delivered_message INTEGER
);
CREATE TABLE IF NOT EXISTS voice_reply_targets (
    chat INTEGER NOT NULL, message INTEGER NOT NULL, task TEXT NOT NULL, PRIMARY KEY (chat, message)
);
CREATE TABLE IF NOT EXISTS voice_telegram_receipts (
    kind TEXT NOT NULL, item INTEGER NOT NULL, chat INTEGER NOT NULL, message INTEGER NOT NULL,
    PRIMARY KEY (kind, item)
);
"""


class MeetingAssignments:
    def __init__(self, service: Service) -> None:
        self.service = service

    def _schema(self, db) -> None:
        db.executescript(_SCHEMA)
        db.execute('CREATE TABLE IF NOT EXISTS employee_messages (id INTEGER PRIMARY KEY, at TEXT NOT NULL, '
                   'person TEXT NOT NULL, name TEXT NOT NULL, text TEXT NOT NULL, about TEXT NOT NULL)')

    def note_message(self, user: int, text: str, about: str = '') -> str | None:
        """Сообщение сотрудника вне открытого поручения: запоминаем, чтобы помощник мог ответить руководителю."""
        service = self.service
        with service.database() as db, db:
            self._schema(db)
            person = self._employee(db, user)
            found = service.organization().resolve(person) if person else None
            if found is None:
                return None
            db.execute('INSERT INTO employee_messages (at, person, name, text, about) VALUES (?, ?, ?, ?, ?)',
                       (service.clock().isoformat(timespec='minutes'), found.id, found.name, text, about))
            return found.name

    def protocol_message(self, chat: int, thread: int, message: int, protocol: int) -> None:
        with self.service.database() as db, db:
            self._schema(db)
            db.execute('INSERT OR IGNORE INTO voice_protocol_messages VALUES (?, ?, ?, ?)',
                       (chat, thread, message, protocol))

    def protocol_for_message(self, chat: int, thread: int, reply: int | None) -> tuple[int, int] | None:
        with self.service.database() as db:
            self._schema(db)
            row = db.execute(
                'SELECT d.id, d.revision, p.confirmed FROM voice_protocol_messages m JOIN drafts d ON d.id=m.protocol '
                'LEFT JOIN voice_plans p ON p.protocol=d.id WHERE m.chat=? AND m.thread=? '
                'AND (? IS NULL OR m.message=?) ORDER BY m.message DESC LIMIT 1',
                (chat, thread, reply, reply),
            ).fetchone()
            return (row['id'], row['revision']) if row and not row['confirmed'] else None

    def _draft(self, db, protocol: int, revision: int):
        row = self.service._draft_row(db, protocol, revision)
        if not row['source'].startswith(ABSENT_SOURCE):
            raise ValueError('Откройте протокол встречи, где агент участвовал за вас.')
        return row

    def _slots(self, db, request: Request, now: datetime) -> tuple[datetime, datetime]:
        profile = self.service.profile
        zone, day = profile.timezone, request.day
        if day - now.date() > timedelta(days=90):
            raise Clarify('На какую дату в ближайшие 90 дней назначить встречу?',
                          request.meeting_span, prefix='Следующая встреча ')
        end_day = max(now.date(), day)
        occupied = (*self.service._calendar_events(
            db, datetime.combine(now.date(), time.min, zone),
            datetime.combine(end_day + timedelta(days=1), time.min, zone)),
            *fixed_blocks(profile, now.date(), end_day))
        opening, closing = profile.calendar_protection.work_start, profile.calendar_protection.work_end

        def available_slots(first, last, duration, extra=()):
            slot = first
            while slot + duration <= last:
                if slot > now and not overlaps(slot, slot + duration, (*occupied, *extra)):
                    yield slot
                slot += timedelta(minutes=15)

        requested = datetime.combine(day, request.at or time(11), zone)
        alternative = next(available_slots(max(datetime.combine(day, opening, zone), requested),
                                           datetime.combine(day, closing, zone), _DURATION), None)
        if request.at:
            # Explicit times can be outside working hours, but must still be free.
            if requested <= now or overlaps(requested, requested + _DURATION, occupied):
                if alternative:
                    # No questions to the manager: take the nearest free slot that day.
                    return self._with_check(alternative, now, request, available_slots)
                suggestion = ''
                raise Clarify(f'{when(requested)} занято.{suggestion} На какое время поставить встречу?',
                              request.meeting_span, prefix='Следующая встреча ', day=day)
            start = requested
        elif alternative:
            start = alternative
        else:
            raise Clarify(f'На {day:%d.%m} нет свободного получаса после 11:00. Когда назначить встречу?',
                          request.meeting_span, prefix='Следующая встреча ')
        return self._with_check(start, now, request, available_slots)

    @staticmethod
    def _with_check(start, now, request, available_slots):
        zone = start.tzinfo
        # Prefer 18:00. For a late send, look a little later the same evening.
        earliest = datetime.combine(now.date(), time(18), zone)
        evening_end = datetime.combine(now.date(), time(23, 59), zone)
        check = next(available_slots(earliest, min(evening_end, start), _CHECK_DURATION), None)
        if check is None:
            check = next(available_slots(datetime.combine(now.date(), time(17), zone),
                                         min(earliest, start), _CHECK_DURATION), None)
        if check is None:
            raise Clarify('Сегодня вечером до встречи нет окна для контроля. Когда назначить следующую встречу?',
                          request.meeting_span, prefix='Следующая встреча ')
        return start, check

    def save(self, protocol: int, revision: int, text: str) -> Plan:
        service = self.service
        now = service.clock().astimezone(service.profile.timezone)
        organization = service.organization()
        request = parse(text, organization, service.profile.id, now)
        with service.database() as db, db:
            self._schema(db)
            db.execute('BEGIN IMMEDIATE')
            self._draft(db, protocol, revision)
            previous = db.execute('SELECT * FROM voice_plans WHERE protocol=?', (protocol,)).fetchone()
            if previous and previous['confirmed']:
                raise ValueError('Поручения по этому протоколу уже подтверждены.')
            start, check = self._slots(db, request, now)
            triage = Triage(service.profile, organization)
            tasks = tuple(Task(item.person.id, item.person.name, item.text, item.due or start,
                               self._approval(triage, item.person, item.text, now)) for item in request.tasks)
            if len({(item.person, normalize(item.text)) for item in tasks}) != len(tasks):
                raise ValueError('В плане повторяется одно поручение. Пришлите общий список без дублей.')
            plan = Plan(protocol, (previous['revision'] + 1) if previous else 1, revision, start, check, tasks)
            if len(plan.render(service.profile.name).encode('utf-16-le')) > 8192:
                raise ValueError('Сократите поручения, чтобы план поместился в одной карточке.')
            payload = asdict(plan)
            del payload['sent']
            db.execute(
                'INSERT INTO voice_plans (protocol, payload, revision) VALUES (?, ?, ?) '
                'ON CONFLICT(protocol) DO UPDATE SET payload=excluded.payload, revision=excluded.revision',
                (protocol, json.dumps(payload, ensure_ascii=False, default=lambda obj: obj.isoformat()), plan.revision),
            )
        return plan

    def _approval(self, triage: Triage, person: Person, task: str, now: datetime) -> str | None:
        service = self.service
        role = triage.organization.role_of(person, service.profile.id)
        message = Email('voice-assignment', now, service.profile.name, '', 'подчинённый',
                        f'{person.id}@company.example', '', task, '')
        return triage._needs_approval(message, role)

    def quick_order(self, protocol: int, revision: int) -> str:
        # Одна кнопка на итоге встречи: поручения из протокола + следующая встреча, без диктовки.
        with self.service.database() as db:
            self._schema(db)
            body = self._draft(db, protocol, revision)['body']
        orders, section = [], ''
        for line in body.splitlines():
            if line.startswith('## '):
                section = line[3:].strip()
                continue
            if section not in ('Предложенные поручения', 'Поручения') or not line.lstrip().startswith('- '):
                continue
            match = re.search(r'исполнитель:\s*([^;]+)', line, re.I)
            if not match or re.match(r'\s*(не\s|нет\b|—|-|\?|агент|ии-агент|tbd)', match.group(1), re.I):
                # Без исполнителя поручение не раздаётся: оно уже в «Ждут вашего решения».
                continue
            text = re.sub(r'^-\s*(\[[ xX]\]\s*)?', '', line.strip()).split(';')[0]
            text = re.sub(r'⟨[^⟩]*⟩', '', text)
            text = re.sub(r'\([^)]*\)', '', text)
            text = re.sub(r'^открытый вопрос:\s*(вопрос\s+)?', '', text.strip(), flags=re.I)
            # Парсер принимает слова с заглавной за имена: «ИИ-модели» → «модели».
            text = re.sub(r'ИИ-', '', text).replace(' ИИ ', ' ').strip(' .')
            if text:
                orders.append(f'{match.group(1).strip()} — {text.lower()}.')  # заглавные в тексте задачи парсер принимает за имена («Т-Про»)
        # Кнопка не задаёт вопросов: поручение, на котором парсер спотыкается, укорачиваем до первой запятой,
        # а если и так не выходит — пропускаем (оно остаётся в протоколе для ручной раздачи).
        from .meeting_assignment_parse import Clarify, parse
        organization = self.service.organization()
        now = self.service.clock().astimezone(self.service.profile.timezone)
        tail = ' Встречаемся в понедельник в одиннадцать утра.'
        clean = []
        for order in orders:
            owner_part, _, task_part = order.partition(' — ')
            stripped = f'{owner_part} — {_without_people(task_part, organization, owner_part)}'
            # «…и согласовать с ИТ-директором» разбор читает как ещё одного человека: хвост согласования отрезаем.
            core = re.split(r'\s+и\s+(?:согласовать|обсудить|сверить|уточнить)\s+с\b', stripped)[0].rstrip('.') + '.'
            variants = dict.fromkeys((order, stripped, core, order.split(',')[0].rstrip('.') + '.',
                                      stripped.split(',')[0].rstrip('.') + '.'))
            for variant in variants:
                try:
                    parse(' '.join(clean + [variant]) + tail, organization, self.service.profile.id, now)
                except (Clarify, ValueError):
                    continue
                clean.append(variant)
                break
        if not clean:
            raise ValueError('В протоколе нет поручений с исполнителями. Нажмите «Раздать поручения» и назовите их.')
        return ' '.join(clean) + tail

    def plan(self, protocol: int, revision: int) -> Plan:
        with self.service.database() as db:
            self._schema(db)
            return self._plan(db, protocol, revision)

    def _plan(self, db, protocol: int, revision: int) -> Plan:
        row = db.execute('SELECT * FROM voice_plans WHERE protocol=?', (protocol,)).fetchone()
        if row is None or row['revision'] != revision:
            raise ValueError('Карточка уже изменилась. Используйте последнюю версию плана.')
        plan = Plan.from_row(row)
        if not plan.sent:
            self._draft(db, protocol, plan.source_revision)
        return plan

    def _assignment_text(self, task: Task, plan: Plan, title: str) -> str:
        style = self.service.style_profile()
        name = short_name(task.name) if style.address != 'вы' else task.name.split()[0]
        greeting = f'{style.greeting}, {name}!' if style.greeting else f'{name}, привет.'
        # Short internal requests are the profile fallback when the learned sample is empty.
        if not style.assignment_phrases and re.match(r'^[а-яё-]+ть(?:ся)?\b', task.text, re.I):
            style = replace(style, assignment_phrases=('Прошу',))
        action = style.draft_assignment(task.text)
        action = action[0].upper() + action[1:]
        question = 'Если что-то нужно, пишите.' if style.address == 'вы' else 'Если что-то нужно, пиши.'
        signature = style.signature or self.service.profile.name
        reply = 'Ответьте' if style.address == 'вы' else 'Ответь'
        return (f'{greeting}\nУ нас была встреча «{title}». {action}\n'
                f'Срок — {when(task.due)}. {question}\n'
                f'Приглашаю на «{MEETING_TITLE}» · {when(plan.start)} ({plan.start:%Z}). '
                f'До {plan.check:%H:%M %d.%m} жду короткий статус. {reply} на это сообщение.\n'
                f'{signature}\nПередано ИИ-помощником по поручению.')

    def confirm(self, protocol: int, revision: int, *, report_chat: int, report_thread: int,
                task_chat: int, task_thread: int) -> Plan:
        service = self.service
        organization = service.organization()
        now = service.clock().astimezone(service.profile.timezone)
        gcal_events: list = []
        with service.database() as db, Registry(db, service.profile, HashEmbeddings()) as registry:
            self._schema(db)
            with db:
                db.execute('BEGIN IMMEDIATE')
                plan = self._plan(db, protocol, revision)
                if plan.sent:
                    # Artifacts have already been committed on a previous confirmation.
                    return plan
                draft = self._draft(db, protocol, plan.source_revision)
                if min(plan.check, plan.start, *(task.due for task in plan.tasks)) <= now:
                    raise ValueError('Время в карточке прошло. Нажмите «Поправить» и обновите план.')
                events = service._calendar_events(db, now, plan.start + _DURATION)
                protected = fixed_blocks(service.profile, now.date(), plan.start.date())
                if (overlaps(plan.check, plan.check + _CHECK_DURATION, (*events, *protected))
                        or overlaps(plan.start, plan.start + _DURATION, (*events, *protected))):
                    raise ValueError('Календарь изменился. Нажмите «Поправить» и уточните время.')
                service.validate_meeting_slot(db, plan.check, plan.check + _CHECK_DURATION)
                service.validate_meeting_slot(db, plan.start, plan.start + _DURATION,
                                              extra=(Event(CHECKPOINT_TITLE, plan.check, plan.check + _CHECK_DURATION),))

                people = {}
                for task in plan.tasks:
                    person = organization.resolve(task.person)
                    if person is None or person.name != task.name:
                        raise ValueError('Оргструктура изменилась. Обновите карточку поручений.')
                    people[person.id] = person
                triage = Triage(service.profile, organization)
                if any(self._approval(triage, people[task.person], task.text, now) != task.approval
                       for task in plan.tasks):
                    raise ValueError('Правила подтверждения изменились. Нажмите «Поправить» и обновите план.')
                addresses = {key: f'{key}@company.example' for key in people}
                title = next((line[2:] for line in draft['body'].splitlines() if line.startswith('# ')), 'ИИ-агенты')[:160]
                file = f'telegram/voice-assignments-{protocol}.txt'
                mentions = tuple(
                    Mention(task.text, task.name, task.due.date(), when(task.due), False,
                            Source(file, title, None, now.date().isoformat(), f'L{i}', task.text))
                    for i, task in enumerate(plan.tasks, 1)
                )
                registry.approve(Protocol(file, title, now.date(), mentions))
                tracker = service._followup(db)
                demo_mail = service.demo_mail_enabled()
                for i, task in enumerate(plan.tasks, 1):
                    task_id = f'{FOLLOWUP_PREFIX}{protocol}:{i}'
                    message = self._assignment_text(task, plan, title)
                    registry_task, = db.execute(
                        'SELECT task_id FROM assignment_mentions WHERE profile_id=? AND file=? AND locator=?',
                        (service.profile.id, file, f'L{i}'),
                    ).fetchone()
                    db.execute('INSERT INTO voice_deliveries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)',
                               (task_id, protocol, task.person, task.name, registry_task, message, addresses[task.person],
                                task_chat, task_thread))
                    if demo_mail:
                        queue_mail(db, f'{task_id}:mail', 'voice_assignment', (addresses[task.person],),
                                   'Поручение и приглашение на встречу по ИИ-агентам', message, now)
                    tracker.start(task_id, task.text, task.person, short_name(task.name), due=min(plan.check, task.due))

                names = ', '.join(dict.fromkeys(task.name for task in plan.tasks))
                # Календарь — только Google руководителя, без писем-приглашений (Максим, 27.11).
                invite = False
                gcal_events = [(f'{CHECKPOINT_TITLE} — ждём ответы: {names}', plan.check, plan.check + _CHECK_DURATION),
                               (MEETING_TITLE, plan.start, plan.start + _DURATION)]
                queue_event(db, f'voice:{protocol}:check', f'{CHECKPOINT_TITLE} — ждём ответы: {names}',
                            plan.check, plan.check + _CHECK_DURATION, now, 'followup', invite=invite)
                queue_event(db, f'voice:{protocol}:meeting', MEETING_TITLE, plan.start, plan.start + _DURATION, now,
                            'followup', self._calendar_addresses(tuple(addresses.values())), rsvp=True, invite=invite)
                db.execute('UPDATE voice_plans SET confirmed=1, report_chat=?, report_thread=? WHERE protocol=?',
                           (report_chat, report_thread, protocol))
                service._event(db, 'assignments_dispatched', f'Подтверждено поручений со встречи · {len(plan.tasks)}')
            materialize(db, service.directory)
        if gcal_events:
            try:
                from .demo_dayplan import send_invites
                send_invites({}, gcal_events, group='assign')
            except Exception as exc:  # noqa: BLE001 — календарь не должен ронять раздачу поручений
                import logging
                logging.getLogger(__name__).warning('google calendar failed: %s', exc)
        return plan

    def materialize(self) -> None:
        with self.service.database() as db:
            materialize(db, self.service.directory)

    def registry_tasks(self, db) -> set[str]:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='voice_deliveries'").fetchone():
            return set()
        return {row[0] for row in db.execute('SELECT registry_task FROM voice_deliveries')}

    def stop_for_registry(self, db, tracker, registry_task: str) -> None:
        # The caller already holds the registry's transaction.
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='voice_deliveries'").fetchone():
            for (task,) in db.execute('SELECT task FROM voice_deliveries WHERE registry_task=?', (registry_task,)):
                tracker.stop(task)

    def _calendar_addresses(self, addresses: tuple[str, ...]) -> tuple[str, ...]:
        if self.service._calendar() is None:
            return addresses
        transport = self.service.mail_transport()
        if transport is None:
            return ()
        return tuple(dict.fromkeys(target for address in addresses for target in transport.addresses(address)))

    def invite(self, selector: str) -> tuple[str, str]:
        service = self.service
        person = service.organization().resolve(selector)
        if person is None or person.id == service.profile.id:
            raise ValueError('Укажите ID сотрудника из оргструктуры, например /tasklink p03.')
        if person.id in service.settings.chats().values():
            raise ValueError(f'{person.name} уже привязан к Telegram через профиль.')
        token = token_urlsafe(18)
        with service.database() as db, db:
            self._schema(db)
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM voice_people WHERE person=?', (person.id,)).fetchone():
                raise ValueError(f'{person.name} уже привязан к Telegram.')
            db.execute('DELETE FROM voice_invites WHERE person=?', (person.id,))
            db.execute('INSERT INTO voice_invites VALUES (?, ?, ?)',
                       (self._digest(token), person.id, (service.clock() + timedelta(hours=24)).isoformat()))
        return person.name, f'voice_{token}'

    @staticmethod
    def _digest(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def bind(self, token: str, chat: int) -> Person:
        service = self.service
        with service.database() as db, db:
            self._schema(db)
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT person, expires FROM voice_invites WHERE digest=?',
                             (self._digest(token),)).fetchone()
            if row is None or datetime.fromisoformat(row['expires']) <= service.clock():
                raise ValueError('Ссылка устарела или уже использована. Попросите руководителя выпустить новую.')
            person = service.organization().resolve(row['person'])
            if person is None or chat <= 0:
                raise ValueError('Привязка доступна сотруднику в личном чате с ботом.')
            if chat in service.settings.chats() or db.execute('SELECT 1 FROM voice_people '
                                                               'WHERE person=? OR telegram_chat_id=?',
                          (person.id, chat)).fetchone():
                raise ValueError('Этот сотрудник или аккаунт уже привязан.')
            db.execute('INSERT INTO voice_people VALUES (?, ?)', (person.id, chat))
            db.execute('DELETE FROM voice_invites WHERE digest=?', (self._digest(token),))
        return person

    def pending(self, protocol: int | None = None):
        with self.service.database() as db:
            self._schema(db)
            rows = db.execute(
                'SELECT d.*, p.telegram_chat_id FROM voice_deliveries d '
                'LEFT JOIN voice_people p ON p.person=d.assignee '
                'WHERE d.delivered_chat IS NULL AND (? IS NULL OR d.protocol=?) ORDER BY d.protocol, d.rowid',
                (protocol, protocol),
            )
            configured = {person: chat for chat, person in self.service.settings.chats().items()}
            return tuple(self._contact(row, configured) for row in rows)

    @staticmethod
    def _has_followups(db) -> bool:
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='followup_tasks'").fetchone() is not None

    @staticmethod
    def _contact(row, configured):
        return {**dict(row), 'telegram_chat_id': configured.get(row['assignee'], row['telegram_chat_id'])}

    def delivered(self, task: str, chat: int, message: int, *, fallback: bool) -> None:
        service = self.service
        with service.database() as db:
            self._schema(db)
            with db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute('SELECT * FROM voice_deliveries WHERE task=?', (task,)).fetchone()
                if row is None or row['delivered_chat'] is not None:
                    return
                db.execute('UPDATE voice_deliveries SET delivered_chat=?, delivered_message=? WHERE task=?',
                           (chat, message, task))
                self._remember_reply_target(db, task, chat, message)
                if fallback:
                    queue_mail(db, f'{task}:mail', 'voice_assignment', (row['address'],),
                               'Поручение и приглашение на встречу по ИИ-агентам', row['text'], service.clock())
            materialize(db, service.directory)

    def recipient(self, task: str):
        with self.service.database() as db:
            self._schema(db)
            row = db.execute(
                'SELECT d.*, p.telegram_chat_id FROM voice_deliveries d '
                'LEFT JOIN voice_people p ON p.person=d.assignee '
                'WHERE task=?', (task,)
            ).fetchone()
            configured = {person: chat for chat, person in self.service.settings.chats().items()}
            return self._contact(row, configured)

    @staticmethod
    def _remember_reply_target(db, task: str, chat: int, message: int) -> None:
        db.execute('INSERT OR IGNORE INTO voice_reply_targets VALUES (?, ?, ?)', (chat, message, task))

    def notice_pending(self, notice: int) -> bool:
        with self.service.database() as db:
            return db.execute('SELECT 1 FROM followup_outbox WHERE id=? AND sent=0', (notice,)).fetchone() is not None

    def reminder_delivered(self, task: str, chat: int, message: int, notice: int, *, fallback: bool, text: str) -> None:
        service = self.service
        with service.database() as db:
            self._schema(db)
            with db:
                db.execute('BEGIN IMMEDIATE')
                self._remember_reply_target(db, task, chat, message)
                if fallback:
                    address, = db.execute('SELECT address FROM voice_deliveries WHERE task=?', (task,)).fetchone()
                    queue_mail(db, f'followup:{notice}', 'followup_reminder', (address,),
                               'Напоминание по поручению', text, service.clock())
                service._followup(db).acknowledge(notice)
            if fallback:
                materialize(db, service.directory)

    def reply_tasks(self, user: int, chat: int, quoted: int | None, *, team: bool = False) -> tuple[str, ...] | None:
        with self.service.database() as db:
            self._schema(db)
            if team:
                return tuple(row['task'] for row in db.execute(
                    'SELECT task FROM voice_reply_targets WHERE chat=? AND message=?', (chat, quoted),
                ))
            person = self._employee(db, user)
            if person is None:
                return None
            if quoted is not None:
                return tuple(row['task'] for row in db.execute(
                    'SELECT target.task FROM voice_reply_targets target JOIN voice_deliveries d ON d.task=target.task '
                    'WHERE target.chat=? AND target.message=? AND d.assignee=?', (chat, quoted, person),
                ))
            if chat != user:
                return ()
            if not self._has_followups(db):
                return ()
            # Без цитаты: поручения этому человеку из последнего протокола. Уже отвеченные тоже —
            # второе сообщение («готово» после «ок») привязывается к тому же поручению.
            rows = db.execute(
                'SELECT d.task, d.protocol, f.stopped FROM voice_deliveries d JOIN followup_tasks f ON f.task_id=d.task '
                'WHERE d.assignee=? AND d.delivered_chat IS NOT NULL ORDER BY d.protocol DESC', (person,)
            ).fetchall()
            if not rows:
                return ()
            newest = [row for row in rows if row['protocol'] == rows[0]['protocol']]
            open_ = [row['task'] for row in newest if not row['stopped']]
            return tuple(open_) if open_ else tuple(row['task'] for row in newest)

    def latest_team_tasks(self, chat: int) -> tuple[tuple[str, int], ...]:
        """Open team tasks of the newest protocol: (task, team message) for a reply without quoting."""
        with self.service.database() as db:
            self._schema(db)
            if not self._has_followups(db):
                return ()
            rows = db.execute(
                'SELECT target.task, MIN(target.message) AS message, d.protocol FROM voice_reply_targets target '
                'JOIN voice_deliveries d ON d.task=target.task '
                'JOIN followup_tasks f ON f.task_id=target.task AND f.stopped=0 '
                'WHERE target.chat=? GROUP BY target.task ORDER BY d.protocol DESC', (chat,),
            ).fetchall()
            if not rows:
                return ()
            newest = rows[0]['protocol']
            return tuple((row['task'], row['message']) for row in rows if row['protocol'] == newest)

    def _employee(self, db, user: int) -> str | None:
        configured = self.service.settings.chats()
        if user in configured:
            person = configured[user]
            return person if person != self.service.profile.id else None
        row = db.execute('SELECT person FROM voice_people WHERE telegram_chat_id=?', (user,)).fetchone()
        return row['person'] if row and row['person'] not in configured.values() else None

    def person_name(self, user: int) -> str | None:
        with self.service.database() as db:
            self._schema(db)
            person = self._employee(db, user)
        found = self.service.organization().resolve(person) if person else None
        return found.name if found else None

    def task_brief(self, task: str) -> tuple[str, str]:
        with self.service.database() as db:
            row = db.execute('SELECT title, name FROM followup_tasks WHERE task_id=?', (task,)).fetchone()
        return (row['title'], row['name']) if row else ('', '')

    def reply(self, user: int, task: str, event: str, text: str, *,
              team_target: tuple[int, int] | None = None, understood=None) -> None:
        service = self.service
        with service.database() as db, db:
            self._schema(db)
            db.execute('BEGIN IMMEDIATE')
            if team_target is None:
                row = db.execute(
                    'SELECT assignee FROM voice_deliveries WHERE task=? AND assignee=? AND delivered_chat IS NOT NULL',
                    (task, self._employee(db, user)),
                ).fetchone()
            else:
                row = db.execute(
                    'SELECT d.assignee FROM voice_reply_targets target JOIN voice_deliveries d ON d.task=target.task '
                    'WHERE target.chat=? AND target.message=? AND target.task=?', (*team_target, task),
                ).fetchone()
            if row is None:
                raise ValueError('Ответ доступен только исполнителю этого поручения.')
            if understood is None:
                service._followup(db).receive(task, row['assignee'], event, text)
            else:
                service._followup(db).receive(task, row['assignee'], event, text, summary=understood.for_leader(),
                                              next_step=understood.next_step)

    def pending_reports(self, protocol: int | None = None):
        with self.service.database() as db:
            self._schema(db)
            return db.execute(
                'SELECT p.* FROM voice_plans p WHERE p.confirmed=1 AND p.report_sent=0 '
                'AND NOT EXISTS (SELECT 1 FROM voice_deliveries d WHERE d.protocol=p.protocol '
                'AND d.delivered_chat IS NULL) AND (? IS NULL OR p.protocol=?) ORDER BY p.protocol',
                (protocol, protocol),
            ).fetchall()

    def report_sent(self, protocol: int, chat: int, message: int) -> None:
        with self.service.database() as db, db:
            self._schema(db)
            db.execute('UPDATE voice_plans SET report_sent=1 WHERE protocol=?', (protocol,))
            self._receipt(db, 'report', protocol, chat, message)

    @staticmethod
    def _receipt(db, kind: str, item: int, chat: int, message: int) -> None:
        db.execute('INSERT OR IGNORE INTO voice_telegram_receipts VALUES (?, ?, ?, ?)', (kind, item, chat, message))

    def notice_sent(self, notice: int, chat: int, message: int) -> None:
        with self.service.database() as db, db:
            self._schema(db)
            self.service._followup(db).acknowledge(notice)
            self._receipt(db, 'followup', notice, chat, message)
