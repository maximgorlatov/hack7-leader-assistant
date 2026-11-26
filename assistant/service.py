from __future__ import annotations

import argparse
import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from email import policy
from email.parser import BytesParser
from pathlib import Path

from .authority import format_rub, record_expense
from .corrections import Corrections
from .delivery import ADDRESS, SCHEMA as ARTIFACTS, materialize, queue_event, queue_mail
from .embeddings import HashEmbeddings
from .mail_groups import copies_label, mail_key
from .memory import Memory, Source, protocol_sources
from .metrics import closure_stats
from .models import Action, Email, Organization, Person, Proposal, normalize, read_inbox
from .morning import Event, MorningPlan, build_plan, parse_calendar
from .profile_store import Profiles
from .proactive import reply_draft, reply_key
from .protocol_edit import apply_rules, followups, revised
from .protocols import Mention, Protocol, parse_protocol, read_protocols
from .providers import TriageProvider, make_provider
from .registry import Registry
from .settings import Settings, checked_id
from .tasks import overdue_by_date, owned_open, read_tasks
from .triage import Decision, Triage

SCHEMA = ARTIFACTS + '''
CREATE TABLE IF NOT EXISTS mail_items (
    id INTEGER PRIMARY KEY,
    source_id TEXT UNIQUE NOT NULL,
    received_day TEXT NOT NULL,
    payload TEXT NOT NULL,
    decision TEXT NOT NULL,
    first_action TEXT NOT NULL,
    resolution TEXT
);
CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY,
    source TEXT UNIQUE NOT NULL,
    body TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    ready_at TEXT NOT NULL,
    meeting_day TEXT NOT NULL,
    recipients TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'draft',
    announced INTEGER NOT NULL DEFAULT 0,
    approved_day TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    created TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS morning_deliveries (
    day TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS conversation (
    id INTEGER PRIMARY KEY,
    role TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    payload TEXT NOT NULL,
    result TEXT
);
'''
DEMO_PLAN_DAY = date(2026, 12, 8)
DEMO_METRICS_DAY = date(2026, 12, 11)

CORRECTION_ACTIONS = {
    'всегда ко мне': Action.ASK,
    'в сводку': Action.DIGEST,
    'делегировать': Action.DELEGATE,
    'игнорировать': Action.IGNORE,
    'авто': Action.AUTO,
    **{action.value: action for action in Action},
}


def _now() -> datetime:
    return datetime.now(UTC)


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _email(row: sqlite3.Row) -> Email:
    return Email.from_row(json.loads(row['payload']))


def _decision(row: sqlite3.Row) -> Decision:
    data = json.loads(row['decision'])
    data['action'] = Action(data['action'])
    if data['assignee']:
        data['assignee'] = Person(**data['assignee'])
    return Decision(**data)


def _decision_priority(decision: Decision) -> int:
    return 2 if decision.source == 'mandatory' else int(decision.action == Action.ASK)


def _chat_excerpt(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def _chat_event(event: Event) -> dict:
    return {'title': event.title, 'start': event.start, 'end': event.end, 'all_day': event.all_day}


def _chat_source(source: Source) -> dict:
    return {'file': source.file, 'meeting': source.meeting, 'date': source.date, 'locator': source.locator}


@dataclass(frozen=True)
class Draft:
    id: int
    body: str
    revision: int
    status: str


@dataclass(frozen=True)
class ChatAction:
    kind: str
    mail_id: str = ''
    route: str = ''
    body: str = ''
    due: str = ''
    key: str = ''


class Service:
    def __init__(self, settings: Settings, profile_id: str, *,
                 clock: Callable[[], datetime] = _now, provider: TriageProvider | None = None) -> None:
        settings = settings.active()
        self.settings = settings
        self.profile = Profiles(settings).get(checked_id(profile_id))
        self.dataset = settings.data_for(profile_id)
        self.directory = settings.state / profile_id
        self.directory.mkdir(parents=True, exist_ok=True)
        self.db_path = self.directory / 'assistant.sqlite3'
        self.clock = clock
        self.provider = provider

    def today(self) -> date:
        if self.settings.demo and self.clock is _now:
            return DEMO_PLAN_DAY
        return self.clock().astimezone(self.profile.timezone).date()

    @contextmanager
    def database(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.db_path, timeout=15)) as db:
            db.row_factory = sqlite3.Row
            db.executescript(SCHEMA)
            Corrections(db)
            yield db

    def registry(self) -> Registry:
        return Registry(self.db_path, self.profile, HashEmbeddings())

    def organization(self) -> Organization:
        source = self.dataset / 'org_structure.csv'
        return Organization.load(source) if source.is_file() else Organization(())

    def inbox(self) -> list[Email]:
        source = self.dataset / 'inbox.csv'
        return read_inbox(source) if source.is_file() else []

    def _protocol_archive(self) -> Path:
        if self.profile.id == self.settings.dataset_profile:
            return Path(self.settings.env().get('ASSISTANT_PROTOCOLS') or self.dataset.parent / 'protocols')
        return self.dataset / 'protocols'

    def _triage(self, db: sqlite3.Connection, *, with_provider: bool = False) -> Triage:
        provider = self.provider
        if with_provider and provider is None and not self.settings.demo:
            config = self.settings.env()
            name = config.get('MODEL_PROVIDER') or 'codex'
            if name != 'rules':
                provider = make_provider(name, config)
        return Triage(self.profile, self.organization(), provider, Corrections(db))

    def _event(self, db: sqlite3.Connection, kind: str, detail: str) -> None:
        db.execute('INSERT INTO events (created, kind, detail) VALUES (?, ?, ?)',
                   (self.clock().astimezone(self.profile.timezone).isoformat(), kind, detail))

    def _address(self, selector: str, organization: Organization) -> str | None:
        if ADDRESS.fullmatch(selector):
            return selector
        person = organization.resolve(selector)
        if person is None:
            candidates = [p for p in organization.people if normalize(p.name.split()[0]) == normalize(selector)]
            person = candidates[0] if len(candidates) == 1 else None
        if person is not None:
            return f'{person.id}@company.example'
        if normalize(selector) == normalize(self.profile.name):
            return f'{self.profile.id}@outlook.invalid'
        return None

    def _queue_triage(self, db: sqlite3.Connection, key: str, email: Email, decision: Decision) -> None:
        if decision.action == Action.DELEGATE and decision.assignee:
            recipient = f'{decision.assignee.id}@company.example'
            queue_mail(db, key, 'mail_delegated', (recipient,), f'Поручение: {email.subject}',
                       f'{decision.reason}\n\nОт {email.from_email}\n{email.body}', self.clock())
        if decision.expense_kopecks is not None:
            record_expense(db, self.profile.id, email, decision.expense_kopecks, self.profile.expense_limit_rub)
            if ADDRESS.fullmatch(email.from_email):
                queue_mail(db, key, 'expense_approved', (email.from_email,), f'Согласовано: {email.subject}',
                           f'Согласован расход {format_rub(decision.expense_kopecks)}.', self.clock())

    def _mail_groups(self, db: sqlite3.Connection) -> dict[tuple[str, str, str], list[sqlite3.Row]]:
        groups = {}
        for row in db.execute('SELECT * FROM mail_items ORDER BY id'):
            groups.setdefault(mail_key(_email(row)), []).append(row)
        return groups

    def _sync_mail_copies(self, db: sqlite3.Connection) -> None:
        """Reconcile local outbox entries created before grouping was introduced."""
        artifacts = {}
        for row in db.execute("SELECT * FROM artifacts WHERE kind IN ('mail_delegated', 'expense_approved') "
                              "ORDER BY rowid"):
            prefix, _, item = row['key'].partition(':')
            if prefix in ('mail', 'manual-mail', 'corrected-mail') and item.isdecimal():
                artifacts.setdefault(int(item), []).append(row)
        parser = BytesParser(policy=policy.SMTP)
        for group in self._mail_groups(db).values():
            if len(group) < 2:
                continue
            kept = set()
            for row in group:
                for artifact in artifacts.get(row['id'], ()):
                    key, kind = artifact['key'], artifact['kind']
                    target = (kind, artifact['recipient'].casefold())
                    if target in kept:
                        db.execute('INSERT OR IGNORE INTO retired_mail_artifacts VALUES (?)', (key,))
                        db.execute('DELETE FROM artifacts WHERE key=?', (key,))
                        continue
                    kept.add(target)
                    if kind == 'mail_delegated':
                        email = _email(row)
                        subject = ' '.join(f'Поручение: {email.subject}{copies_label(len(group))}'.split())
                        if artifact['subject'] != subject:
                            message = parser.parsebytes(artifact['content'])
                            message.replace_header('Subject', subject)
                            db.execute('UPDATE artifacts SET subject=?, content=? WHERE key=?',
                                       (subject, message.as_bytes(), key))

    def ingest(self, through: datetime | None = None, *, emails: list[Email] | None = None) -> int:
        cutoff = through or self.clock()
        inserted = 0
        with self.database() as db:
            known = {row[0] for row in db.execute('SELECT source_id FROM mail_items')}
            triage = self._triage(db, with_provider=True)
            pending = {}
            for email in self.inbox() if emails is None else emails:
                received = email.received
                if received.tzinfo is None:
                    received = received.replace(tzinfo=self.profile.timezone)
                received = received.astimezone(self.profile.timezone)
                if email.id not in known and received <= cutoff:
                    known.add(email.id)
                    pending.setdefault(mail_key(email), []).append((email, received.date(), triage.classify(email)))
            with db:
                db.execute('BEGIN IMMEDIATE')
                existing = self._mail_groups(db)
                for group in existing.values():
                    finished = next((row for row in group if row['resolution']), None)
                    if finished is not None:
                        db.executemany('UPDATE mail_items SET resolution=? WHERE id=?',
                                       ((finished['resolution'], row['id']) for row in group
                                        if row['resolution'] is None))
                for key, group in pending.items():
                    previous = existing.get(key, [])
                    finished = next((row for row in previous if row['resolution']), None)
                    email, _, chosen = max(group, key=lambda item: _decision_priority(item[2]))
                    upgraded = False
                    if previous:
                        old = max(previous, key=lambda row: _decision_priority(_decision(row)))
                        prior = _decision(finished if finished is not None else old)
                        if finished is not None and finished['resolution'] == 'corrected' and chosen.source == 'mandatory':
                            finished = None
                            upgraded = True
                        elif finished is not None or _decision_priority(chosen) <= _decision_priority(prior):
                            chosen = prior
                        else:
                            upgraded = True
                    payload = _json(asdict(chosen))
                    if upgraded:
                        db.executemany('UPDATE mail_items SET decision=?, resolution=NULL WHERE id=?',
                                       ((payload, row['id']) for row in previous))
                    for new, received_day, original in group:
                        cursor = db.execute(
                            'INSERT OR IGNORE INTO mail_items '
                            '(source_id, received_day, payload, decision, first_action, resolution) VALUES (?, ?, ?, ?, ?, ?)',
                            (new.id, received_day.isoformat(), _json(asdict(new)), payload, original.action,
                             finished['resolution'] if finished is not None else None),
                        )
                        if cursor.rowcount:
                            inserted += 1
                            if not previous and new.id == email.id:
                                self._queue_triage(db, f'mail:{cursor.lastrowid}', email, chosen)
                self._sync_mail_copies(db)
                if inserted:
                    self._event(db, 'mail_processed', f'Письма разобраны · {inserted}')
            materialize(db, self.directory)
        return inserted

    def plan(self, today: date | None = None) -> tuple[MorningPlan, dict[str, int]]:
        today = today or self.today()
        cutoff = datetime.combine(today, self.profile.morning_at, self.profile.timezone)
        self.ingest(cutoff if self.settings.demo else min(cutoff, self.clock()))
        with self.registry() as registry:
            tasks = registry.assignments(today)
        with self.database() as db:
            rows = db.execute('SELECT * FROM mail_items WHERE resolution IS NULL ORDER BY id').fetchall()
            plan = self._build_plan(today, db, [(_email(row), _decision(row)) for row in rows], tasks)
            with db:
                for slot in self.profile.protected_slots:
                    if today.weekday() in slot.weekdays:
                        start = datetime.combine(today, slot.start, self.profile.timezone)
                        end = datetime.combine(today, slot.end, self.profile.timezone)
                        key = f'strategy:{today}:{slot.start}:{slot.end}:{slot.title}'
                        queue_event(db, key, slot.title, start, end, self.clock(), 'strategy')
            materialize(db, self.directory)
            ids = {row['source_id']: row['id'] for row in rows}
        return plan, ids

    def _build_plan(self, today, db, triaged, assignments) -> MorningPlan:
        calendar = self.dataset / 'calendar.ics'
        snapshot = self.dataset / 'tasks.csv'
        extra = tuple(event for (content,) in db.execute("SELECT content FROM artifacts WHERE kind='followup'")
                      for event in parse_calendar(content.decode('utf-8-sig'), self.profile.timezone))
        archive = self._protocol_archive()
        return build_plan(today, self.profile, calendar if calendar.is_file() else None,
                          snapshot if snapshot.is_file() else None, triaged,
                          assignments=assignments, extra_events=extra, organization=self.organization(),
                          protocols=tuple(read_protocols(archive)) if archive.is_dir() else ())

    def _mail_for_chat(self, db: sqlite3.Connection, today: date, triage: Triage):
        cutoff = (datetime.combine(today, self.profile.morning_at, self.profile.timezone)
                  if self.settings.demo else self.clock())
        end_of_day = datetime.combine(today, time.max, self.profile.timezone)
        stored = {row['source_id']: row for row in db.execute('SELECT * FROM mail_items ORDER BY id')}
        emails = {email.id: email for email in self.inbox()}
        emails.update((row['source_id'], _email(row)) for row in stored.values())
        groups = {}
        for email in emails.values():
            received = email.received.replace(tzinfo=email.received.tzinfo or self.profile.timezone)
            if received <= cutoff or (self.settings.demo and email.id in stored and received <= end_of_day):
                groups.setdefault(mail_key(email), []).append(email)
        for group in groups.values():
            records = [(email, stored.get(email.id)) for email in group]
            finished = next((row for _, row in records if row is not None and row['resolution']), None)
            candidates = [(email, row, _decision(row) if row is not None else triage.classify(email))
                          for email, row in records]
            email, row, decision = max(candidates, key=lambda item: (_decision_priority(item[2]),
                                                                       item[1] is not None))
            yield email, row, decision, group, finished

    def chat_snapshot(self, question: str) -> dict:
        today = self.today()
        with self.registry() as registry:
            assignments = registry.assignments(today)
        with self.database() as db:
            triage = self._triage(db)
            mail = []
            triaged = []
            for email, row, decision, group, finished in self._mail_for_chat(db, today, triage):
                pending = finished is None and decision.action == Action.ASK
                draft = reply_draft(email, decision) if pending else decision.draft
                mail.append({
                    'id': email.id, 'received': email.received.isoformat(),
                    **({'copies': [item.id for item in group]} if len(group) > 1 else {}),
                    'from': f'{email.from_name} <{email.from_email}>', 'subject': email.subject,
                    'body': _chat_excerpt(' '.join(email.body.split()), 300), 'pending': pending,
                    'processed': row is not None,
                    'decision': decision.action, 'reason': decision.reason,
                    **({'draft': draft} if draft else {}),
                    **({'reply_key': reply_key(email, draft)} if pending and ADDRESS.fullmatch(email.from_email)
                       else {}),
                    **({'resolution': finished['resolution']} if finished is not None else {}),
                    **({'assignee': decision.assignee.name} if decision.assignee else {}),
                    'can_delegate': pending and row is not None,
                    'can_reply': (row is not None and bool(ADDRESS.fullmatch(email.from_email))
                                  and not (finished is not None and finished['resolution'] == 'reply')),
                })
                if finished is None:
                    triaged.extend((item, decision) for item in group)
            plan = self._build_plan(today, db, triaged, assignments)
            approved = db.execute("SELECT id, meeting_day, body FROM drafts WHERE status='approved' AND meeting_day<=?",
                                  (today.isoformat(),)).fetchall()
            history = [{'role': row['role'], 'body': _chat_excerpt(row['body'], 600)} for row in db.execute(
                'SELECT role, body FROM (SELECT id, role, body FROM conversation ORDER BY id DESC LIMIT 10) ORDER BY id'
            )]
            routes = triage.routes
        archive = self._protocol_archive()
        local_sources = tuple(source for row in approved for source in
                              protocol_sources(f'telegram/protocol-{row["id"]}.txt', row['body'], row['meeting_day']))
        with Memory(self.directory / 'chat-memory.sqlite3', HashEmbeddings()) as memory:
            if archive.is_dir() and not memory.indexed(self.profile):
                memory.index(self.profile, self.dataset, archive)
            search_query = question
            if len(question.split()) <= 5:
                earlier = next((turn['body'] for turn in reversed(history) if turn['role'] == 'user'), '')
                search_query = f'{question}\n{earlier}'
            hits = memory.search(self.profile, search_query, 5, kinds=('summary', 'transcript'), extra=local_sources)
        task_file = self.dataset / 'tasks.csv'
        snapshot = read_tasks(task_file) if task_file.is_file() else ()
        people = {person.id: person.name for person in self.organization().people}
        return {
            'profile': {key: getattr(self.profile, key) for key in (
                'name', 'goals', 'style', 'timezone', 'expense_limit_rub',
                'never_without_confirmation', 'allowed_without_confirmation',
            )},
            'date': plan.today,
            'day_plan': {
                **{key: [_chat_event(event) for event in getattr(plan, key)] for key in ('meetings', 'protected')},
                'conflicts': [{'protected': block.title, 'meeting': event.title, 'start': event.start}
                              for block, event in plan.conflicts],
                'commitments': [{'title': item.title, 'due': item.due, 'overdue': item.due < today,
                                 'promised': item.promised, 'source': _chat_source(item.source), 'reminder': item.line()}
                                for item in plan.commitments],
                'meeting_reminders': [
                    {'key': item.key, 'meeting': _chat_event(item.event), 'task': item.task_title,
                     'owner': item.owner, 'due': item.due, 'basis': item.basis} for item in plan.meeting_reminders
                    if self.settings.demo or item.event.start >= self.clock()
                ],
            },
            'mail': mail, 'tasks': [{'id': task.id, 'title': task.title, 'owner': task.owner,
                                     'due': task.due, 'overdue': task.overdue_by_date(today)}
                                    for task in snapshot if task.active],
            'assignments': [{'id': task.id, 'title': task.title, 'owner': people.get(task.owner, task.owner),
                             'deadline': task.deadline, 'overdue': task.overdue(today),
                             'source': _chat_source(task.mentions[-1].source)} for task in assignments if task.active],
            'protocols': [{**_chat_source(hit.source), 'fragment': hit.source.fragment}
                          for hit in hits if hit.score > 0],
            'history': history,
            'people': people,
            'routes': {key: person.id for key, person in routes.items()},
        }

    def confirm_mail_offer(self, key: str) -> str:
        with self.database() as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                triage = self._triage(db)
                for email, _, decision, _, finished in self._mail_for_chat(db, self.today(), triage):
                    if finished is not None or decision.action != Action.ASK or not ADDRESS.fullmatch(email.from_email):
                        continue
                    draft = reply_draft(email, decision)
                    if reply_key(email, draft) != key:
                        continue
                    queue_key = f'mail-offer:{reply_key(email, "")}'
                    if not db.execute('SELECT 1 FROM artifacts WHERE key=?', (queue_key,)).fetchone():
                        queue_mail(db, queue_key, 'mail_reply', (email.from_email,), f'Re: {email.subject}',
                                   draft, self.clock())
                        self._event(db, 'mail_reply', f'Промежуточный ответ подтверждён · {email.subject}')
                    break
                else:
                    raise ValueError('Черновик изменился или письмо уже рассмотрено. Обновите план.')
            materialize(db, self.directory)
        return 'Ответ поставлен в локальную очередь Outlook. Решение по запросу остаётся за вами.'

    def confirm_meeting_reminder(self, key: str) -> str:
        today = self.today()
        with self.database() as db, Registry(db, self.profile, HashEmbeddings()) as registry:
            with db:
                db.execute('BEGIN IMMEDIATE')
                plan = self._build_plan(today, db, [], registry.assignments(today))
                reminder = next((item for item in plan.meeting_reminders if item.key == key), None)
                if reminder is None or (not self.settings.demo and reminder.event.start < self.clock()):
                    raise ValueError('Напоминание уже не актуально. Обновите план.')
                address = self._address(reminder.owner, self.organization())
                if address is None:
                    raise ValueError('Для напоминания нужен адрес исполнителя в оргструктуре.')
                queue_mail(db, f'meeting-reminder:{key}', 'meeting_reminder', (address,),
                           f'Напоминание · {reminder.task_title}',
                           f'К встрече «{reminder.event.title}» в {reminder.event.start:%H:%M} сообщите, пожалуйста, '
                           f'статус задачи «{reminder.task_title}». Срок по задаче — {reminder.due:%d.%m.%Y}.',
                           self.clock())
            materialize(db, self.directory)
        return f'Напоминание для {reminder.owner} поставлено в локальную очередь Outlook.'

    def _chat_mail(self, db: sqlite3.Connection, source_id: str) -> sqlite3.Row:
        row = db.execute('SELECT * FROM mail_items WHERE source_id=?', (source_id,)).fetchone()
        if row is None:
            raise ValueError('Письмо пока недоступно для действий. Обновите /plan.')
        return row

    def _prepare_chat_action(self, db: sqlite3.Connection, action: ChatAction) -> tuple[ChatAction, str]:
        if action.kind == 'assign':
            assignee = self._assignee(db, action.route)
            if not action.body or len(action.body) > 500 or '\n' in action.body or '\r' in action.body:
                raise ValueError('Укажите краткий текст поручения одной строкой.')
            due = date.fromisoformat(action.due).isoformat() if action.due else ''
            return (ChatAction('assign', route=assignee.id, body=action.body, due=due),
                    f'Поручить · {assignee.name}\n{action.body}\nСрок · {due or "не указан"}')
        row = self._chat_mail(db, action.mail_id)
        email = _email(row)
        group = self._same_mail(db, email)
        subject = f'{email.subject}{copies_label(len(group))}'
        if action.kind == 'delegate':
            self._mail_row(db, row['id'])
            assignee = self._assignee(db, action.route)
            return (ChatAction('delegate', email.id, assignee.id), f'Делегировать · {assignee.name}\n{subject}')
        if action.kind != 'reply' or not action.body or len(action.body) > 6000 or not ADDRESS.fullmatch(email.from_email):
            raise ValueError('Не удалось подготовить ответ к этому письму.')
        if any(entry['resolution'] == 'reply' for entry in group):
            raise ValueError('Ответ на эту группу уже поставлен в очередь.')
        return (ChatAction('reply', email.id, body=action.body),
                f'Ответить · {email.from_email}\nТема · Re: {subject}\n\n{action.body}')

    def save_chat_turn(self, question: str, answer: str, action: ChatAction | None) -> tuple[int, str] | None:
        with self.database() as db, db:
            db.execute('BEGIN IMMEDIATE')
            proposal = None
            if action is not None:
                try:
                    canonical, preview = self._prepare_chat_action(db, action)
                except ValueError:
                    pass
                else:
                    cursor = db.execute('INSERT INTO chat_actions (payload) VALUES (?)', (_json(asdict(canonical)),))
                    proposal = (cursor.lastrowid, preview)
            db.executemany('INSERT INTO conversation (role, body) VALUES (?, ?)',
                           (('user', question), ('assistant', answer)))
            db.execute('DELETE FROM conversation WHERE id NOT IN (SELECT id FROM conversation ORDER BY id DESC LIMIT 10)')
        return proposal

    def reset_chat(self) -> None:
        with self.database() as db, db:
            db.execute('DELETE FROM conversation')
            db.execute('DELETE FROM chat_actions WHERE result IS NULL')

    def confirm_chat_action(self, item: int) -> str:
        with self.database() as db, Registry(db, self.profile, HashEmbeddings()) as registry:
            with db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute('SELECT payload, result FROM chat_actions WHERE id=?', (item,)).fetchone()
                if row is None:
                    raise ValueError('Предложение больше недоступно. Задайте вопрос снова.')
                result = row['result']
                if result is None:
                    action, _ = self._prepare_chat_action(db, ChatAction(**json.loads(row['payload'])))
                    result = self._execute_chat_action(db, registry, item, action)
                    db.execute('UPDATE chat_actions SET result=? WHERE id=?', (result, item))
            materialize(db, self.directory)
        return result

    def _execute_chat_action(self, db: sqlite3.Connection, registry: Registry, item: int, action: ChatAction) -> str:
        if action.kind == 'assign':
            today, file = self.today(), f'telegram/assignment-{item}'
            due = date.fromisoformat(action.due) if action.due else None
            source = Source(file, 'telegram', None, today.isoformat(), 'L1', action.body)
            task = Mention(action.body, action.route, due, None, False, source)
            registry.approve(Protocol(file, 'Поручение из Telegram', today, (task,)))
            registry.dispatch(file, today)
            self._sync_notices(db)
            self._event(db, 'assignments_dispatched', f'Поручение подтверждено · {action.body}')
            return 'Поручение внесено в реестр и поставлено в локальную очередь.'
        row = self._chat_mail(db, action.mail_id)
        if action.kind == 'delegate':
            return self._resolve_mail(db, row['id'], 'delegate', action.route)
        email = _email(row)
        queue_mail(db, f'chat-reply:{item}', 'mail_reply', (email.from_email,), f'Re: {email.subject}',
                   action.body, self.clock())
        db.executemany("UPDATE mail_items SET resolution='reply' WHERE id=?",
                       ((entry['id'],) for entry in self._same_mail(db, email)))
        self._event(db, 'mail_decision', f'Ответ подтверждён · {email.subject}')
        return 'Ответ поставлен в локальную очередь Outlook.'

    def _mail_row(self, db: sqlite3.Connection, item: int) -> sqlite3.Row:
        row = db.execute('SELECT * FROM mail_items WHERE id=?', (item,)).fetchone()
        if (row is None or _decision(row).action != Action.ASK
                or any(entry['resolution'] for entry in self._same_mail(db, _email(row)))):
            raise ValueError('Решение уже принято или письмо недоступно.')
        return row

    def _same_mail(self, db: sqlite3.Connection, email: Email) -> list[sqlite3.Row]:
        return self._mail_groups(db).get(mail_key(email), [])

    def resolve_mail(self, item: int, outcome: str, route: str = '') -> str:
        with self.database() as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                result = self._resolve_mail(db, item, outcome, route)
            materialize(db, self.directory)
        return result

    def _assignee(self, db: sqlite3.Connection, route: str) -> Person:
        assignee = self._triage(db).routes.get(route) or self.organization().resolve(route)
        if assignee is None:
            raise ValueError('Укажите существующий маршрут, ID или полное имя сотрудника.')
        return assignee

    def _resolve_mail(self, db: sqlite3.Connection, item: int, outcome: str, route: str) -> str:
        email = _email(self._mail_row(db, item))
        key = f'manual-mail:{item}'
        if outcome == 'delegate':
            assignee = self._assignee(db, route)
            result = f'Делегировано · {assignee.name}'
            self._queue_triage(db, key, email, Decision(Action.DELEGATE, result, 'leader', assignee))
        elif outcome in ('approve', 'reject'):
            result = 'Запрос утверждён руководителем.' if outcome == 'approve' else 'Запрос отклонён руководителем.'
            if ADDRESS.fullmatch(email.from_email):
                queue_mail(db, key, 'mail_decision', (email.from_email,), email.subject, result, self.clock())
        else:
            raise ValueError('Неизвестное решение.')
        db.executemany('UPDATE mail_items SET resolution=? WHERE id=?',
                       ((outcome, row['id']) for row in self._same_mail(db, email)))
        self._sync_mail_copies(db)
        self._event(db, 'mail_decision', f'{result} · {email.subject}')
        return result
    def correct_mail(self, item: int, text: str) -> str:
        instruction, _, note = text.partition('|')
        instruction = normalize(instruction)
        route = None
        action = CORRECTION_ACTIONS.get(instruction)
        if instruction.startswith('делегировать '):
            action, route = Action.DELEGATE, instruction.split(maxsplit=1)[1]
        if action is None:
            action, note = Action.ASK, text
        with self.database() as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                email = _email(self._mail_row(db, item))
                triage = self._triage(db)
                group = self._same_mail(db, email)
                guarded = any(triage.classify(_email(row)).source == 'mandatory' for row in group)
                if guarded:
                    action, route = Action.ASK, None
                rule = f'Для писем от {email.from_email} с темой «{email.subject}» — {action.value.replace("_", " ")}'
                if route:
                    rule += f' ({route})'
                if note.strip():
                    rule += f'. {note.strip()}'
                proposal = Proposal(action, rule, route)
                if guarded:
                    triage.corrections.save(self.profile.id, email, proposal)
                    decision = Decision(Action.ASK, rule, 'leader_note')
                else:
                    decision = triage.correct(email, proposal)
                triage.corrections.remember_mail(self.profile.id, email, rule)
                payload = _json(asdict(decision))
                db.executemany('UPDATE mail_items SET decision=?, resolution=? WHERE id=?',
                               ((payload, 'corrected' if decision.action != Action.ASK else None, row['id'])
                                for row in group))
                self._queue_triage(db, f'corrected-mail:{item}', email, decision)
                self._sync_mail_copies(db)
                self._event(db, 'correction', f'Выучена правка · {email.subject}')
            materialize(db, self.directory)
        return rule

    def stage_protocol(self, source: str, body: str, ended_at: datetime, recipients: tuple[str, ...]) -> Draft:
        if not source.strip():
            raise ValueError('Укажите идентификатор встречи.')
        if ended_at.tzinfo is None:
            ended_at = ended_at.replace(tzinfo=self.profile.timezone)
        if ended_at > self.clock():
            raise ValueError('Укажите фактическое время окончания встречи, не в будущем.')
        if not body.strip() or len(body) > 100_000:
            raise ValueError('Текст протокола должен содержать от 1 до 100 000 символов.')
        if not recipients or any(not ADDRESS.fullmatch(address) for address in recipients):
            raise ValueError('Укажите адреса участников встречи.')
        with self.database() as db, db:
            db.execute('BEGIN IMMEDIATE')
            existing = db.execute('SELECT * FROM drafts WHERE source=?', (source,)).fetchone()
            if existing:
                return self._draft(existing)
            body = apply_rules(body.strip(), Corrections(db).protocol_rules(self.profile.id)).strip()
            self._check_protocol(body)
            ended = ended_at.astimezone(UTC)
            ready = self.clock().astimezone(UTC)
            cursor = db.execute(
                'INSERT INTO drafts (source, body, ended_at, ready_at, meeting_day, recipients) VALUES (?, ?, ?, ?, ?, ?)',
                (source, body, ended.isoformat(), ready.isoformat(),
                 ended_at.astimezone(self.profile.timezone).date().isoformat(), _json(recipients)),
            )
            elapsed = (ready - ended).total_seconds()
            self._event(db, 'protocol_ready', f'Протокол готов за {elapsed:.1f} с')
            return Draft(cursor.lastrowid, body, 1, 'draft')

    def _check_protocol(self, body: str) -> None:
        if not body.strip() or len(body) > 100_000:
            raise ValueError('Некорректный размер текста протокола.')
        followups(body, self.profile)

    @staticmethod
    def _draft(row: sqlite3.Row) -> Draft:
        return Draft(row['id'], row['body'], row['revision'], row['status'])

    def _draft_row(self, db: sqlite3.Connection, item: int, revision: int | None = None) -> sqlite3.Row:
        row = db.execute('SELECT * FROM drafts WHERE id=?', (item,)).fetchone()
        if row is None or revision is not None and row['revision'] != revision:
            raise ValueError('Версия протокола изменилась. Откройте актуальную через /protocol.')
        return row

    def drafts(self, *, unannounced: bool = False) -> tuple[Draft, ...]:
        with self.database() as db:
            where = ' AND announced=0' if unannounced else ''
            return tuple(self._draft(row) for row in db.execute(
                f"SELECT * FROM drafts WHERE status != 'approved'{where} ORDER BY id"))

    def mark_announced(self, item: int) -> None:
        with self.database() as db, db:
            db.execute('UPDATE drafts SET announced=1 WHERE id=?', (item,))

    def edit_protocol(self, item: int, revision: int, text: str) -> tuple[Draft, str]:
        with self.database() as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = self._draft_row(db, item, revision)
            if row['status'] != 'draft':
                raise ValueError('Этот протокол уже принят к рассылке.')
            body, rules = revised(row['body'], text)
            self._check_protocol(body)
            Corrections(db).remember(self.profile.id, 'protocol', str(item), rules)
            db.execute('UPDATE drafts SET body=?, revision=revision+1 WHERE id=?', (body, item))
            self._event(db, 'correction', 'Выучена правка протокола')
        messages = []
        for _, before, after in rules:
            messages.append(f'«{before}» → «{after}»' if after else f'удалять строку «{before}»')
        return Draft(item, body, revision + 1, 'draft'), '\n'.join(messages)

    def _sync_notices(self, db: sqlite3.Connection) -> None:
        organization = self.organization()
        rows = db.execute(
            'SELECT rowid, kind, recipient, message FROM assignment_outbox WHERE profile_id=? ORDER BY rowid',
            (self.profile.id,),
        )
        for row in rows:
            recipient = self._address(row['recipient'], organization)
            message, kind = row['message'], row['kind']
            if recipient is None:
                recipient = self._address(self.profile.name, organization)
                message = f'Уточните адрес для «{row["recipient"]}». {message}'
                kind = 'assign_owner'
            queue_mail(db, f'notice:{row["rowid"]}', kind, (recipient,), message, message, self.clock())

    def approve_protocol(self, item: int, revision: int) -> str:
        with self.database() as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                row = self._draft_row(db, item, revision)
                if row['status'] == 'draft':
                    db.execute("UPDATE drafts SET status='approving', approved_day=? WHERE id=?",
                               (self.today().isoformat(), item))
                row = self._draft_row(db, item, revision)
            if row['status'] == 'approved':
                materialize(db, self.directory)
                return 'Протокол уже утверждён. Локальная рассылка готова.'

            file = f'telegram/protocol-{item}.txt'
            day = date.fromisoformat(row['meeting_day'])
            protocol = parse_protocol(row['body'], file, meeting_day=day)
            with self.registry() as registry:
                ids = registry.approve(protocol)
                registry.dispatch(file, date.fromisoformat(row['approved_day']))
            recipients = tuple(json.loads(row['recipients']))
            events = followups(row['body'], self.profile)
            with db:
                db.execute('BEGIN IMMEDIATE')
                if self._draft_row(db, item, revision)['status'] != 'approved':
                    queue_mail(db, f'protocol:{item}', 'protocol', recipients,
                               f'Протокол · {protocol.title}', row['body'], self.clock())
                    for index, (start, end, title) in enumerate(events):
                        queue_event(db, f'protocol:{item}:event:{index}', title, start, end,
                                    self.clock(), 'followup', recipients)
                    self._sync_notices(db)
                    db.execute("UPDATE drafts SET status='approved' WHERE id=?", (item,))
                    count = db.execute(
                        'SELECT count(*) FROM assignment_outbox WHERE profile_id=? AND event_key=? '
                        "AND kind IN ('assignment', 'assign_owner')", (self.profile.id, file),
                    ).fetchone()[0]
                    self._event(db, 'assignments_dispatched',
                                f'Поручения разосланы · {count}. Встреч в календаре · {len(events)}')
            materialize(db, self.directory)
        return (f'Протокол утверждён. Поручения в реестре · {len(ids)}. '
                f'Встречи в календаре · {len(events)}. Outlook-очередь готова.')

    def remind(self, today: date | None = None) -> int:
        with self.registry() as registry:
            count = len(registry.remind(today or self.today()))
        with self.database() as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                self._sync_notices(db)
                if count:
                    self._event(db, 'deadlines_checked', f'Контроль сроков · уведомлений {count}')
            materialize(db, self.directory)
        return count

    def morning_sent(self, today: date, *, mark: bool = False) -> bool:
        with self.database() as db, db:
            if mark:
                db.execute('INSERT OR IGNORE INTO morning_deliveries VALUES (?)', (today.isoformat(),))
            return db.execute('SELECT 1 FROM morning_deliveries WHERE day=?', (today.isoformat(),)).fetchone() is not None

    def metrics(self, today: date | None = None) -> dict:
        today = today or (DEMO_METRICS_DAY if self.settings.demo else self.today())
        start = today - timedelta(days=today.weekday())
        with self.registry() as registry:
            tasks = closure_stats(registry.assignments(today))
        snapshot_path = self.dataset / 'tasks.csv'
        snapshot = read_tasks(snapshot_path) if snapshot_path.is_file() else ()
        attention = set(owned_open(snapshot, self.profile.name)) | set(overdue_by_date(snapshot, today))
        with self.database() as db:
            mail = db.execute(
                'SELECT count(*) AS total, count(*) FILTER (WHERE first_action != ?) AS autonomous, '
                'count(*) FILTER (WHERE resolution IS NULL AND json_extract(decision, "$.action")=?) AS pending '
                'FROM mail_items WHERE received_day BETWEEN ? AND ?',
                (Action.ASK, Action.ASK, start.isoformat(), today.isoformat()),
            ).fetchone()
            protocols = db.execute(
                'SELECT ended_at, ready_at FROM drafts WHERE meeting_day BETWEEN ? AND ?',
                (start.isoformat(), today.isoformat()),
            ).fetchall()
            seconds = sum((datetime.fromisoformat(row['ready_at']) - datetime.fromisoformat(row['ended_at'])).total_seconds()
                          for row in protocols)
            assumption = self.profile.time_assumptions
            minutes = (mail['autonomous'] * assumption.minutes_per_email
                       + assumption.delegated_meetings_per_week * assumption.minutes_per_meeting
                       + len(protocols) * assumption.minutes_per_protocol)
            return {
                'week_start': start, 'through': today, 'hours': round(minutes / 60, 2),
                'assumptions': assumption, 'mail_total': mail['total'], 'mail_autonomous': mail['autonomous'],
                'mail_pending': mail['pending'], 'mail_percent': (round(100 * mail['autonomous'] / mail['total'], 1)
                                                               if mail['total'] else None),
                'protocols': len(protocols), 'protocol_seconds': round(seconds / len(protocols), 1) if protocols else None,
                'tasks': tasks, 'open_before': sum(task.active for task in snapshot), 'open_after': len(attention),
                'corrections': Corrections(db).learned_count(self.profile.id),
            }

    def events(self) -> list[sqlite3.Row]:
        with self.database() as db:
            return db.execute('SELECT created, kind, detail FROM events ORDER BY id DESC LIMIT 30').fetchall()


def main() -> None:
    parser = argparse.ArgumentParser(description='Импорт событий и работа с поручениями')
    parser.add_argument('--profile', default='p01')
    parser.add_argument('--demo', action='store_true')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('ingest')
    commands.add_parser('remind')
    stage = commands.add_parser('stage-protocol')
    stage.add_argument('file', type=Path)
    stage.add_argument('--meeting-id', required=True)
    stage.add_argument('--ended-at', type=datetime.fromisoformat, required=True)
    stage.add_argument('--recipient', action='append', required=True)
    close = commands.add_parser('close')
    close.add_argument('task_id')
    args = parser.parse_args()
    try:
        service = Service(Settings.load(demo=args.demo), args.profile)
        match args.command:
            case 'ingest':
                print(f'Новых писем · {service.ingest()}')
            case 'remind':
                print(f'Уведомлений · {service.remind()}')
            case 'stage-protocol':
                draft = service.stage_protocol(args.meeting_id, args.file.read_text(encoding='utf-8-sig'),
                                               args.ended_at, tuple(args.recipient))
                print(f'Протокол #{draft.id} · {draft.status}')
            case 'close':
                with service.registry() as registry:
                    registry.close(args.task_id, service.today())
                print('Поручение закрыто.')
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
