from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from email import policy
from email.parser import BytesParser
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING

from .authority import format_rub, record_expense
from .autonomy import Autonomy, DecisionKey, Feedback, MailDecision, Trust, allowed, mail_decision_id
from .briefing import Briefing, make_briefing
from .caldav_calendar import CalDAVCalendar, CalendarError
from .calendar_protection import (CalendarBlock, ONE_ON_ONE, SlotConflict, employee_of, first_free, fixed_blocks,
                                  overlaps, propose, protected_kind, week_bounds)
from .corrections import Corrections
from .demo_data import DemoData
from .delivery import (ADDRESS, SCHEMA as ARTIFACTS, MailTransport, demo_mail_routing, materialize, queue_event,
                       queue_mail, seeded_reply)
from .demo_delivery import flush_invites
from .embeddings import HashEmbeddings
from .followup import Followup, FollowupNotice, response_deadline
from .imap_mail import Cursor, ImapMailbox
from .mail_cards import MailCard, MailResponse
from .mail_groups import copies_label, mail_key
from .mail_matrix import MatrixMark, Quadrant, classify_matrix, similarity_key
from .meeting_assignments import ABSENT_SOURCE, FOLLOWUP_PREFIX, MeetingAssignments, personal_protocol
from .memory import Memory, Source, protocol_sources
from .metrics import closure_stats, ru_number
from .model_usage import report as model_usage_report, track
from .models import Action, Email, Organization, Person, Proposal, category_key, normalize, read_inbox
from .morning import Event, MorningPlan, build_plan, day_label, parse_calendar
from .profile_store import Profiles
from .proactive import reply_draft, reply_key
from .protocol_edit import apply_rules, followups, revised
from .protocols import Mention, Protocol, parse_protocol, read_protocols
from .providers import TriageProvider, make_provider
from .registry import WRAPUP_SOURCE_PREFIX, Assignment, Registry
from .settings import Settings, checked_id
from .style import StyleProfile, load_style
from .tasks import overdue_by_date, owned_open
from .triage import INTERNAL_ROLES, Decision, Triage

if TYPE_CHECKING:
    from .meeting_wrapup import Wrapup

LOG = logging.getLogger(__name__)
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
CREATE TABLE IF NOT EXISTS mail_reply_artifacts (
    source_id TEXT NOT NULL, artifact TEXT NOT NULL, PRIMARY KEY (source_id, artifact)
);
CREATE TABLE IF NOT EXISTS imap_cursors (
    mailbox TEXT PRIMARY KEY, validity INTEGER NOT NULL, uid INTEGER NOT NULL, since TEXT NOT NULL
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
CREATE TABLE IF NOT EXISTS protocol_telegram_deliveries (
    draft_id INTEGER PRIMARY KEY, delivered_at TEXT NOT NULL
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
CREATE TABLE IF NOT EXISTS managed_mail_proposals (
    item INTEGER PRIMARY KEY, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mail_card_responses (
    item INTEGER PRIMARY KEY, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mail_card_templates (
    key TEXT PRIMARY KEY, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS telegram_deliveries (
    key TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS mail_queue_order (
    item INTEGER PRIMARY KEY, skipped INTEGER NOT NULL DEFAULT 0, deferred_until TEXT
);
CREATE TABLE IF NOT EXISTS mail_flow_sessions (
    target TEXT PRIMARY KEY, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mail_matrix_items (
    item INTEGER PRIMARY KEY, policy TEXT NOT NULL,
    quadrant INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '', question TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS mail_matrix_corrections (
    signature TEXT PRIMARY KEY, quadrant INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS mail_matrix_demo (
    item INTEGER PRIMARY KEY, as_of TEXT NOT NULL, cycle INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS meeting_requests (
    key TEXT PRIMARY KEY, text TEXT NOT NULL, answer TEXT NOT NULL,
    notice TEXT NOT NULL, needs_decision INTEGER NOT NULL
);
'''
RECORDING_SOURCE_PREFIX = f'{WRAPUP_SOURCE_PREFIX}recording:'

CORRECTION_ACTIONS = {
    'всегда ко мне': Action.ASK,
    'в сводку': Action.DIGEST,
    'делегировать': Action.DELEGATE,
    'игнорировать': Action.IGNORE,
    'авто': Action.AUTO,
    **{action.value: action for action in Action},
}
PROTECTED_MEETING_TASK = re.compile(
    r'\b(?:клиент\w*|партнер\w*|поставщик\w*|подрядчик\w*|внешн\w*|кадр\w*|'
    r'бюджет\w*|зарплат\w*|оплат\w*|рубл\w*|евро|доллар\w*)\b|[₽€$]',
)


def _now() -> datetime:
    return datetime.now(UTC)


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _email(row: sqlite3.Row) -> Email:
    return Email.from_row(json.loads(row['payload']))


def _decision(row: sqlite3.Row, field: str = 'decision') -> Decision:
    data = json.loads(row[field])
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
    leader_absent: bool = False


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
                 clock: Callable[[], datetime] | None = None, provider: TriageProvider | None = None,
                 demo_day: date | None = None) -> None:
        settings = settings.active()
        self.settings = settings
        profile = Profiles(settings).get(checked_id(profile_id))
        self.profile = (replace(profile, require_expense_confirmation=True)
                        if settings.confirm_expenses or settings.mail_matrix else profile)
        self.dataset = settings.data_for(profile_id)
        self.directory = settings.state / profile_id
        self.directory.mkdir(parents=True, exist_ok=True)
        self.db_path = self.directory / 'assistant.sqlite3'
        self.clock = clock or _now
        self.provider = provider
        self.demo_day = (demo_day or settings.replay_day()) if profile_id == settings.dataset_profile else None

    def today(self) -> date:
        return self.clock().astimezone(self.profile.timezone).date()

    def dataset_view(self) -> DemoData:
        return DemoData(self.dataset, self.demo_day or self.today())

    @contextmanager
    def database(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.db_path, timeout=15)) as db:
            db.row_factory = sqlite3.Row
            db.executescript(SCHEMA)
            self._init_mail_leader_reviews(db, Corrections(db))
            yield db

    def _init_mail_leader_reviews(self, db: sqlite3.Connection, corrections: Corrections) -> None:
        exists = "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='mail_leader_reviews'"
        if db.execute(exists).fetchone():
            return
        with db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute(exists).fetchone():
                return
            db.execute('CREATE TABLE mail_leader_reviews (item INTEGER PRIMARY KEY)')
            signatures = {row[0] for row in db.execute('SELECT signature FROM mail_matrix_corrections')}
            if signatures:
                # Старые ручные уточнения сохранены в журнале. Правило для похожих писем само по себе их не помечает.
                for group in self._mail_groups(db).values():
                    if any(self._matrix_signature(email) in signatures and
                           corrections.has_matrix_review(self.profile.id, email) for email in map(_email, group)):
                        self._mark_mail_reviewed(db, group)

    def registry(self) -> Registry:
        return Registry(self.db_path, self.profile, HashEmbeddings())

    def style_profile(self) -> StyleProfile:
        relative = Path('style') / f'{self.profile.id}.yaml'
        override = self.settings.state / 'profiles' / relative
        return load_style(override if override.is_file() else self.settings.profiles / relative)

    def _autonomy(self, db: sqlite3.Connection) -> Autonomy:
        return Autonomy(db, self.profile.id, self.profile.autonomy_threshold)

    def autonomy_rules(self) -> tuple[Trust, ...]:
        with self.database() as db:
            return self._autonomy(db).statuses()

    def set_autonomy(self, key: DecisionKey, enabled: bool) -> Trust:
        with self.database() as db, db:
            db.execute('BEGIN IMMEDIATE')
            return self._autonomy(db).set_enabled(key, enabled)

    def record_mail_feedback(self, email: Email, decisions: tuple[MailDecision, ...],
                             feedback: Feedback) -> tuple[Trust, ...]:
        """Record feedback for the original proposals, using the same identity for mail copies."""
        decision_id = mail_decision_id(email)
        with self.database() as db, db:
            db.execute('BEGIN IMMEDIATE')
            autonomy = self._autonomy(db)
            triage = self._triage(db)
            copies = [email, *(_email(row) for row in self._same_mail(db, email))]
            return tuple(autonomy.record(
                decision, decision_id, feedback,
                eligible=all(allowed(triage, copy, decision) for copy in copies),
            ) for decision in decisions)

    def execute_autonomous_mail(self, email: Email, decisions: tuple[MailDecision, ...], *,
                                announce: bool = True) -> str | None:
        """Queue an eligible batch atomically and leave a durable report for the leader."""
        return self._queue_proposed_mail(email, decisions, announce=announce)

    def approve_proposed_mail(self, email: Email, decisions: tuple[MailDecision, ...], *,
                              unchanged: bool = True) -> str:
        """Handle an explicit approval and register unedited, eligible decisions as feedback."""
        result = self._queue_proposed_mail(email, decisions,
                                           feedback=Feedback.CONFIRMED if unchanged else Feedback.EDITED)
        if result is None:
            raise ValueError('Решение уже принято или распоряжение поставлено в очередь.')
        return result

    def _queue_proposed_mail(self, email: Email, decisions: tuple[MailDecision, ...], *,
                             feedback: Feedback | None = None, item: int | None = None,
                             original: MailDecision | None = None, announce: bool = True) -> str | None:
        if not decisions or len({decision.key for decision in decisions}) != len(decisions):
            raise ValueError('Нужен непустой набор с одним решением каждого типа.')
        if sum(decision.key.kind == 'reply' for decision in decisions) > 1:
            raise ValueError('На письмо допустим один ответ.')
        decision_id = mail_decision_id(email)
        automatic = feedback is None
        resolution = 'autonomous' if automatic else 'approved_proposal'
        with self.database() as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                if item is not None:
                    row = self._mail_row(db, item)
                    if self._mail_proposal(db, row['id']) != (original or decisions[0]):
                        raise ValueError('Предложение изменилось. Обновите карточку.')
                autonomy = self._autonomy(db)
                execution = autonomy.execution(decision_id)
                if execution is not None:
                    report = execution[0] if not automatic or execution[1] == resolution else None
                else:
                    group = self._same_mail(db, email)
                    mark = self._matrix_mark(db, group[0]['id']) if group and self.settings.mail_matrix else None
                    if automatic and mark and mark.question:
                        return None
                    triage = self._triage(db)
                    copies = [email, *(_email(row) for row in group)]
                    if any(row['resolution'] or db.execute(
                        'SELECT 1 FROM artifacts WHERE key=?', (f'mail:{row["id"]}',),
                    ).fetchone() for row in group):
                        return None
                    eligibility = [
                        all(allowed(triage, copy, decision) for copy in copies) for decision in decisions
                    ]
                    if automatic:
                        if any(db.execute('SELECT 1 FROM mail_card_responses WHERE item=?', (row['id'],)).fetchone()
                               for row in group):
                            return None
                        if any(not eligible or not autonomy.can_execute(decision)
                               for decision, eligible in zip(decisions, eligibility, strict=True)):
                            return None
                    else:
                        for decision, eligible in zip(decisions, eligibility, strict=True):
                            original_eligible = all(allowed(triage, copy, original) for copy in copies) if original else eligible
                            autonomy.record(original or decision, decision_id, feedback, eligible=original_eligible)
                    now = self.clock()
                    style = self.style_profile()
                    tracker = self._followup(db, style=style)
                    lines = [f'Получил письмо «{email.subject}».']
                    prefix = 'autonomy' if automatic else 'approved-proposal'
                    for index, decision in enumerate(decisions, 1):
                        key = f'{prefix}:{decision_id}:{index}'
                        if decision.key.kind == 'delegate':
                            person = triage.organization.resolve(decision.key.assignee)
                            if person is None or normalize(person.id) != decision.key.assignee:
                                raise ValueError('Укажите ID исполнителя из оргструктуры.')
                            name = person.name.split()[0]
                            deadline = response_deadline(now, self.profile.timezone, decision.respond_by)
                            due = deadline.astimezone(self.profile.timezone).strftime('%d.%m.%Y, %H:%M')
                            message = (decision.text if decision.as_written
                                       else style.draft_assignment(decision.text, name=name))
                            kind = 'autonomous_assignment' if automatic else 'approved_assignment'
                            queue_mail(db, key, kind, (f'{person.id}@company.example',),
                                       f'Поручение: {email.subject}', f'{message}\nЖду ответ до {due}.', now)
                            tracker.start(key, decision.text, person.id, name, due=deadline)
                            lines.append(f'Поручил · {person.name}\n{decision.text.strip().rstrip(".")}.')
                        else:
                            if not ADDRESS.fullmatch(email.reply_address):
                                raise ValueError('Для ответа нужен адрес отправителя.')
                            message = (decision.text if decision.as_written else
                                       style.draft_reply(decision.text, name=email.from_name.split(' ', 1)[0]))
                            kind = 'autonomous_reply' if automatic else 'approved_reply'
                            if decision.amount_kopecks is not None and eligibility[index - 1]:
                                record_expense(db, self.profile.id, email, decision.amount_kopecks,
                                               self.profile.expense_limit_rub)
                            draft = self._queue_reply(db, key, kind, email, email.subject, message, now)
                            verb = 'Сохранил черновик' if draft else 'Ответил'
                            lines.append(f'{verb} по шаблону «{decision.key.subject}» · {email.from_name}\n{message}')
                    if any(decision.key.kind == 'delegate' for decision in decisions):
                        lines.append('Слежу за ответами.')
                    report = '\n'.join(lines)
                    autonomy.save_execution(decision_id, report, resolution)
                    db.executemany('UPDATE mail_items SET resolution=? WHERE id=?',
                                   ((resolution, row['id']) for row in group))
                    self._event(db, 'autonomy_report' if automatic else 'mail_decision', report)
                if report and not announce:
                    autonomy.acknowledge_report(decision_id)
            materialize(db, self.directory)
        return report

    def pending_autonomy_reports(self) -> tuple[tuple[str, str], ...]:
        with self.database() as db:
            return self._autonomy(db).pending_reports()

    def acknowledge_autonomy_report(self, decision_id: str) -> None:
        with self.database() as db, db:
            self._autonomy(db).acknowledge_report(decision_id)

    def review_autopilot(self, decision_id: str) -> str:
        with self.database() as db, db:
            db.execute('BEGIN IMMEDIATE')
            for row in db.execute("SELECT m.* FROM mail_items m JOIN managed_mail_proposals p ON p.item=m.id "
                                  "WHERE m.resolution='autonomous'"):
                email = _email(row)
                if mail_decision_id(email) == decision_id:
                    proposal = self._mail_proposal(db, row['id'])
                    trust = self._record_proposal_feedback(db, email, proposal, Feedback.EDITED)
                    if trust.review_required:
                        return 'Следующее такое действие поступит на подтверждение.'
        raise ValueError('Правило этого действия недоступно.')

    def _followup(self, db: sqlite3.Connection, *, style: StyleProfile | None = None) -> Followup:
        return Followup(db, self.profile.id, self.profile.timezone, clock=self.clock,
                        style=style if style is not None else self.style_profile())

    def start_followup(self, task_id: str, title: str, assignee: str, name: str, *,
                       due: datetime | date | None = None) -> datetime:
        with self.database() as db, db:
            db.execute('BEGIN IMMEDIATE')
            return self._followup(db).start(task_id, title, assignee, name, due=due)

    def tick_followup(self) -> tuple[FollowupNotice, ...]:
        with self.database() as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                tracker = self._followup(db)
                tracker.tick()
                notices = tracker.pending()
                reminders = [notice for notice in notices if notice.kind == 'reminder'
                             and not notice.task_id.startswith(FOLLOWUP_PREFIX)]
                if self.settings.managed_mail and reminders:
                    organization = self.organization()
                    for notice in reminders:
                        address = self._address(notice.recipient, organization)
                        if address is not None:
                            queue_mail(db, f'followup:{notice.id}', 'followup_reminder', (address,),
                                       'Напоминание по поручению', notice.text, self.clock())
            if self.settings.managed_mail and reminders:
                materialize(db, self.directory)
        return notices

    def flush_mail(self, transport: MailTransport) -> None:
        with self.database() as db, Registry(db, self.profile, HashEmbeddings()) as registry:
            transport.flush(db)
            with db:
                db.execute('BEGIN IMMEDIATE')
                for task, in db.execute(
                    "SELECT DISTINCT a.task_id FROM assignment_mentions a JOIN smtp_deliveries s "
                    "ON a.file='meeting/promise-' || substr(s.artifact, 17) || '.txt' "
                    "WHERE a.profile_id=? AND s.artifact GLOB 'meeting-promise:*'", (self.profile.id,),
                ):
                    registry.close(task, self.clock().astimezone(self.profile.timezone).date())
            materialize(db, self.directory)

    def record_followup_reply(self, task_id: str, assignee: str, reply_id: str, text: str, *,
                              summary: str | None = None, next_step: str | None = None) -> None:
        with self.database() as db, db:
            db.execute('BEGIN IMMEDIATE')
            self._followup(db).receive(task_id, assignee, reply_id, text, summary=summary, next_step=next_step)

    def acknowledge_followup(self, notice_id: int) -> None:
        with self.database() as db, db:
            db.execute('BEGIN IMMEDIATE')
            self._followup(db).acknowledge(notice_id)

    def stop_followup(self, task_id: str) -> None:
        with self.database() as db, db:
            db.execute('BEGIN IMMEDIATE')
            self._followup(db).stop(task_id)

    def organization(self) -> Organization:
        source = self.dataset / 'org_structure.csv'
        return Organization.load(source) if source.is_file() else Organization(())

    def _mailbox(self) -> ImapMailbox | None:
        if (not self.settings.demo and self.settings.mail_source == 'imap'
                and self.profile.id == self.settings.dataset_profile):
            return ImapMailbox.from_config(self.settings.env())
        return None

    def mail_transport(self) -> MailTransport | None:
        if self.profile.id != self.settings.dataset_profile:
            return None
        return MailTransport.from_config(self.settings.env(), mailbox=self._mailbox(), demo=self.settings.demo)

    def demo_mail_enabled(self) -> bool:
        return (self.settings.demo and self.profile.id == self.settings.dataset_profile
                and demo_mail_routing(self.settings.env()))

    def flush_demo_mail(self) -> None:
        if self.demo_mail_enabled():
            try:
                if transport := self.mail_transport():
                    self.flush_mail(transport)
                    try:
                        self._drop_assignment_inbox_copies(transport)
                    except Exception as exc:  # уборка копий не должна ломать рассылку
                        LOG.warning('Уборка копий поручений из входящих: %s', type(exc).__name__)
            except (OSError, ValueError) as exc:
                LOG.warning('Отправка демо-почты из очереди: %s', type(exc).__name__)

    def _drop_assignment_inbox_copies(self, transport: MailTransport) -> None:
        """Демо: поручения уходят на ящик самого Ивана. Копия остаётся в «Отправленных»,
        во входящих её быть не должно (Максим, 27.11). Удаляем только письма от нас с точной темой."""
        import email as _email
        import email.header as _header
        import email.utils  # noqa: F401
        import imaplib
        subject_exact = 'Поручение и приглашение на встречу по ИИ-агентам'
        if not transport.username or not transport.password:
            return
        client = imaplib.IMAP4_SSL('imap.yandex.ru', 993, timeout=20)
        try:
            client.login(transport.username, transport.password)
            client.select('INBOX')
            _, data = client.uid('search', None, 'SINCE', self.clock().strftime('%d-%b-%Y'))
            uids = (data[0] or b'').decode().split()
            if not uids:
                return
            _, rows = client.uid('fetch', ','.join(uids), '(UID BODY.PEEK[HEADER.FIELDS (SUBJECT FROM)])')
            doomed = []
            for row in rows:
                if not isinstance(row, tuple):
                    continue
                meta, raw = row[0].decode(errors='ignore'), row[1].decode(errors='ignore')
                msg = _email.message_from_string(raw)
                subject = str(_header.make_header(_header.decode_header(msg.get('Subject') or ''))).strip()
                sender = _email.utils.parseaddr(str(_header.make_header(_header.decode_header(msg.get('From') or ''))))[1]
                if subject == subject_exact and sender.casefold() == transport.sender.rpartition('<')[2].strip('>').casefold():
                    doomed.append(meta.split('UID ', 1)[1].split()[0].strip(')'))
            if doomed:
                client.uid('STORE', ','.join(doomed), '+FLAGS', r'(\Deleted)')
                client.expunge()
        finally:
            try:
                client.logout()
            except (OSError, imaplib.IMAP4.error):
                pass

    def _invite_config(self) -> dict:
        if self.settings.demo and self.profile.id == self.settings.dataset_profile:
            config = self.settings.env()
            if config.get('ASSISTANT_INVITE_FROM'):
                return config
        return {}

    def demo_invites_enabled(self) -> bool:
        # Календарь — только Google руководителя, писем-приглашений нет (Максим, 27.11).
        return False

    def _calendar(self) -> CalDAVCalendar | None:
        if (not self.settings.demo and self.settings.calendar_source == 'caldav'
                and self.profile.id == self.settings.dataset_profile):
            return CalDAVCalendar.from_config(self.settings.env())
        return None

    def flush_calendar(self) -> None:
        if calendar := self._calendar():
            with self.database() as db:
                calendar.flush(db)
        if config := self._invite_config():
            try:
                with self.database() as db:
                    flush_invites(db, config)
            except (OSError, ValueError) as exc:
                raise CalendarError('Приглашения остались в календарной очереди.') from exc

    def _reply_is_draft(self, email: Email, cc: tuple[str, ...] = ()) -> bool:
        if not email.imap:
            return False
        transport = self.mail_transport()
        return not transport or not transport.addresses(', '.join((email.reply_address, *cc)))

    def _queue_reply(self, db: sqlite3.Connection, key: str, kind: str, email: Email,
                     subject: str, text: str, now: datetime, *, cc: tuple[str, ...] = ()) -> bool:
        options = {'cc': cc} if cc else {}
        draft, seed = False, None
        if email.imap:
            draft = self._reply_is_draft(email, cc)
            subject = email.subject.strip() or 'Без темы'
            if not subject.casefold().startswith('re:'):
                subject = f'Re: {subject}'
            options.update(in_reply_to=email.message_id, references=email.references, draft=draft)
        elif (self.settings.demo and self.demo_day is None and self.profile.id == self.settings.dataset_profile
              and self.settings.env().get('ASSISTANT_SEED_TO')):
            seed = seeded_reply(email.id)
            if seed:
                options.update(in_reply_to=seed[1])
        queued = queue_mail(db, key, kind, (email.reply_address,), subject, text, now, **options)
        if queued and seed:
            db.execute('INSERT INTO smtp_seed_replies VALUES (?, ?)', (key, seed[0]))
        db.execute('INSERT OR IGNORE INTO mail_reply_artifacts VALUES (?, ?)', (email.id, key))
        return draft

    def inbox(self) -> list[Email]:
        if self._mailbox():
            with self.database() as db:
                return [email for row in db.execute('SELECT * FROM mail_items ORDER BY id') if (email := _email(row)).imap]
        return self.dataset_view().inbox()

    def _protocol_archive(self) -> Path:
        if self.profile.id == self.settings.dataset_profile:
            return Path(self.settings.env().get('ASSISTANT_PROTOCOLS') or self.dataset.parent / 'protocols')
        return self.dataset / 'protocols'

    @contextmanager
    def chat_memory(self) -> Iterator[Memory]:
        with Memory(self.directory / 'chat-memory.sqlite3', HashEmbeddings()) as memory:
            archive = self._protocol_archive()
            if archive.is_dir() and not memory.indexed(self.profile):
                memory.index(self.profile, self.dataset, archive)
            yield memory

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
            if ADDRESS.fullmatch(email.reply_address):
                self._queue_reply(db, key, 'expense_approved', email, f'Согласовано: {email.subject}',
                           f'Согласован расход {format_rub(decision.expense_kopecks)}.', self.clock())

    @staticmethod
    def _propose_mail(email: Email, decision: Decision) -> MailDecision | None:
        category = category_key(email.category) or 'входящие'
        if decision.action == Action.DELEGATE and decision.assignee:
            title = ' '.join(email.subject.split()) or 'Входящее письмо'
            return MailDecision(DecisionKey('delegate', category, decision.assignee.id),
                                f'{title}\n\nОт {email.from_name}\n{email.body}')
        if decision.action == Action.AUTO and ADDRESS.fullmatch(email.reply_address):
            if decision.expense_kopecks is not None:
                return MailDecision(DecisionKey('reply', 'expense-in-limit'),
                                    f'Согласован расход {format_rub(decision.expense_kopecks)}.',
                                    amount_kopecks=decision.expense_kopecks)
            return MailDecision(DecisionKey('reply', f'internal:{category}'),
                                decision.draft or 'Письмо получил, спасибо.')
        return None

    @staticmethod
    def _mail_proposal(db: sqlite3.Connection, item: int) -> MailDecision | None:
        row = db.execute('SELECT payload FROM managed_mail_proposals WHERE item=?', (item,)).fetchone()
        if row is None:
            return None
        payload = json.loads(row[0])
        payload['key'] = DecisionKey(**payload['key'])
        if due := payload.get('respond_by'):
            payload['respond_by'] = datetime.fromisoformat(due) if ' ' in due or 'T' in due else date.fromisoformat(due)
        return MailDecision(**payload)

    def _record_proposal_feedback(self, db: sqlite3.Connection, email: Email, proposal: MailDecision,
                                  feedback: Feedback) -> Trust:
        triage = self._triage(db)
        copies = [email, *(_email(row) for row in self._same_mail(db, email))]
        return self._autonomy(db).record(proposal, mail_decision_id(email), feedback,
                                         eligible=all(allowed(triage, copy, proposal) for copy in copies))

    def mail_proposal(self, item: int) -> MailDecision | None:
        with self.database() as db:
            return self._mail_proposal(db, item)

    def mail_needs_review(self, proposal: MailDecision) -> bool:
        with self.database() as db:
            trust = self._autonomy(db).status(proposal.key)
        return trust.enabled and trust.review_required

    def mail_proposal_preview(self, mail: Email, proposal: MailDecision) -> str:
        style = self.style_profile()
        if proposal.key.kind == 'reply':
            if proposal.as_written:
                return proposal.text
            return style.draft_reply(proposal.text, name=mail.from_name.split(' ', 1)[0])
        person = self.organization().resolve(proposal.key.assignee)
        return style.draft_assignment(proposal.text, name=person.name.split()[0] if person else proposal.key.assignee)

    @staticmethod
    def _mail_template_key(email: Email, proposal: MailDecision) -> str:
        return _json((proposal.key.storage_key, normalize(email.from_email),
                      normalize(email.subject), category_key(email.category)))

    def _remembered_mail_proposal(self, db: sqlite3.Connection, email: Email, proposal: MailDecision) -> MailDecision:
        if proposal.amount_kopecks is None:
            match = db.execute('SELECT body FROM mail_card_templates WHERE key=?',
                               (self._mail_template_key(email, proposal),)).fetchone()
            if match:
                return replace(proposal, text=match[0], as_written=True)
        return proposal

    def _process_managed_mail(self) -> None:
        with self.database() as db:
            candidates = []
            for row in db.execute('SELECT m.* FROM mail_items m JOIN managed_mail_proposals p ON p.item=m.id '
                                  "LEFT JOIN telegram_deliveries t ON t.key='mail:' || m.id "
                                  'LEFT JOIN mail_card_responses c ON c.item=m.id '
                                  'WHERE m.resolution IS NULL AND t.key IS NULL AND c.item IS NULL ORDER BY m.id'):
                email = _email(row)
                proposal = self._mail_proposal(db, row['id'])
                candidates.append((email, self._remembered_mail_proposal(db, email, proposal)))
        for email, proposal in candidates:
            self.execute_autonomous_mail(email, (proposal,))

    def telegram_mail_actions(self) -> tuple[tuple[int, Email, Decision, int, MailDecision | None], ...]:
        with self.database() as db:
            return self._telegram_mail_actions(db)

    def _telegram_mail_actions(self, db: sqlite3.Connection, *, include_sent: bool = False, groups=None):
        actions = []
        checks = {}
        autonomy = self._autonomy(db)
        triage = self._triage(db)
        for group in (groups if groups is not None else self._mail_groups(db)).values():
            if any(row['resolution'] for row in group):
                continue
            row = group[0]
            decision = _decision(row)
            if decision.action != Action.ASK:
                continue
            email = _email(row)
            proposal = self._mail_proposal(db, row['id'])
            sent = not include_sent and self._telegram_sent(db, f'mail:{row["id"]}')
            card = (row['id'], email, decision, len(group), proposal)
            mark = self._matrix_mark(db, row['id']) if self.settings.mail_matrix else None
            if mark and mark.question:
                if not sent:
                    actions.append(card)
                continue
            if proposal:
                proposal = self._remembered_mail_proposal(db, email, proposal)
                trust = autonomy.status(proposal.key)
                if (trust.enabled and trust.review_required
                        and all(allowed(triage, _email(copy), proposal) for copy in group)):
                    if sent or proposal.key not in checks:
                        checks[proposal.key] = None if sent else card
                    continue
            if not sent:
                actions.append(card)
        actions.extend(card for card in checks.values() if card is not None)
        return tuple(sorted(actions, key=lambda card: card[0]))

    @staticmethod
    def _telegram_sent(db: sqlite3.Connection, key: str) -> bool:
        return db.execute('SELECT 1 FROM telegram_deliveries WHERE key=?', (key,)).fetchone() is not None

    def telegram_sent(self, key: str) -> bool:
        with self.database() as db:
            return self._telegram_sent(db, key)

    def mark_telegram_sent(self, key: str) -> None:
        with self.database() as db, db:
            db.execute('INSERT OR IGNORE INTO telegram_deliveries VALUES (?)', (key,))

    def telegram_assignment_notices(self) -> tuple[tuple[str, str, str, str], ...]:
        with self.database() as db, Registry(db, self.profile, HashEmbeddings()):
            return tuple(
                (f'notice:{row["rowid"]}', row['message'], row['kind'], row['task_id'])
                for row in db.execute('SELECT rowid, message, kind, task_id FROM assignment_outbox '
                                      'WHERE profile_id=? ORDER BY rowid',
                                      (self.profile.id,))
                if not self._telegram_sent(db, f'notice:{row["rowid"]}')
            )

    def assignment_board(self) -> tuple[Assignment, ...]:
        today = self.today()
        with self.registry() as registry:
            return tuple(sorted((task for task in registry.assignments(today) if task.active),
                                key=lambda task: (task.deadline[0] or date.max, task.title)))

    def employee_briefing(self, selector: str) -> Briefing:
        if not selector.strip():
            raise ValueError('Напишите имя сотрудника после /brief.')
        with self.database() as db, Registry(db, self.profile, HashEmbeddings()) as registry:
            emails = {email.id: email for email in self.inbox()}
            emails.update((row['source_id'], _email(row)) for row in db.execute('SELECT * FROM mail_items'))
            return make_briefing(self, registry, selector, emails.values())

    def due_briefings(self) -> tuple[tuple[str, str], ...]:
        now = self.clock().astimezone(self.profile.timezone)
        minutes = self.profile.calendar_protection.briefing_before_minutes
        if not minutes:
            return ()
        upper = now + timedelta(minutes=minutes)
        with self.database() as db:
            return tuple((key, selector) for event in self._calendar_events(db, now, upper + timedelta(seconds=1))
                         if now <= event.start <= upper and protected_kind(event) == ONE_ON_ONE
                         and (selector := employee_of(event))
                         and not self._telegram_sent(db, key := 'brief:' + hashlib.sha256(
                             f'{event.start.isoformat()}:{normalize(selector)}'.encode()
                         ).hexdigest()[:24]))

    def close_assignment(self, task_id: str) -> str:
        with self.database() as db, Registry(db, self.profile, HashEmbeddings()) as registry, db:
            db.execute('BEGIN IMMEDIATE')
            registry.close(task_id, self.today())
            tracker = self._followup(db)
            for notice_id, in db.execute('SELECT rowid FROM assignment_outbox WHERE profile_id=? AND task_id=?',
                                         (self.profile.id, task_id)):
                tracker.stop(f'notice:{notice_id}')
            MeetingAssignments(self).stop_for_registry(db, tracker, task_id)
        return 'Поручение закрыто.'

    def act_on_overdue(self, task_id: str, operation: str, new_due: str = '', *, active=False) -> str:
        today = self.today()
        with self.database() as db, Registry(db, self.profile, HashEmbeddings()) as registry:
            with db:
                db.execute('BEGIN IMMEDIATE')
                task = next((item for item in registry.assignments(today) if item.id == task_id), None)
                if task is None or not (task.active if active else task.overdue(today)):
                    raise ValueError('Поручение уже закрыто или отсутствует.' if active else 'Поручение больше не просрочено.')
                due, _ = task.deadline
                owner = task.owner or self.profile.name
                if operation == 'take':
                    if normalize(owner) in (normalize(self.profile.name), self.profile.id):
                        raise ValueError('Поручение уже у вас.')
                    registry.revise(task, today, self.profile.name, due)
                    result = f'Поручение «{task.title}» теперь у вас.'
                else:
                    if operation == 'move':
                        try:
                            deadline = date.fromisoformat(new_due)
                        except ValueError as exc:
                            raise ValueError('Введите новый срок в формате ГГГГ-ММ-ДД.') from exc
                        if new_due != deadline.isoformat() or deadline < today:
                            raise ValueError('Укажите сегодняшнюю или будущую дату в формате ГГГГ-ММ-ДД.')
                        if deadline == due:
                            return 'Этот срок уже установлен.'
                        if active and due and deadline <= due:
                            raise ValueError('При продлении укажите дату позже действующего срока.')
                        registry.revise(task, today, owner, deadline)
                        result = f'Новый срок поручения «{task.title}» — {day_label(deadline)}.'
                    elif operation == 'remind':
                        result = f'Напоминание для {owner} поставлено в локальную очередь Outlook.'
                    else:
                        raise ValueError('Неизвестное действие с поручением.')
                    address = self._address(owner, self.organization())
                    if address is None and operation == 'remind':
                        raise ValueError('У исполнителя нет адреса в оргструктуре.')
                    if address is not None:
                        message = (self.style_profile().reminder(owner.split()[0], task.title) if operation == 'remind'
                                   else f'Новый срок по поручению «{task.title}» — {day_label(deadline)}.')
                        key = f'overdue:{task_id}:{today}:{operation}:{due}:{address}'
                        queue_mail(db, key, 'assignment_reminder' if operation == 'remind' else 'assignment_extended',
                                   (address,), f'Поручение · {task.title}', message, self.clock())
                self._event(db, 'assignment_control', result)
            materialize(db, self.directory)
        return result

    def close_followup_notice(self, notice_id: int) -> str:
        with self.database() as db, db:
            db.execute('BEGIN IMMEDIATE')
            tracker = self._followup(db)
            row = db.execute('SELECT task_id FROM followup_outbox WHERE profile_id=? AND id=?',
                             (self.profile.id, notice_id)).fetchone()
            if row is None:
                raise ValueError('Поручение не найдено.')
            tracker.stop(row[0])
        return 'Контроль ответа остановлен.'

    def _mail_groups(self, db: sqlite3.Connection) -> dict[tuple[str, str, str], list[sqlite3.Row]]:
        groups = {}
        seeded = self._seed_ids()
        for row in db.execute('SELECT * FROM mail_items ORDER BY id'):
            if seeded and row['source_id'] not in seeded:
                continue  # демо с живым ящиком: старые письма набора не склеиваются с засеянными
            groups.setdefault(mail_key(_email(row)), []).append(row)
        return groups

    def _has_proposed_reply(self, db: sqlite3.Connection, email: Email) -> bool:
        decision_id = mail_decision_id(email)
        return db.execute(
            "SELECT 1 FROM artifacts WHERE kind IN ('autonomous_reply', 'approved_reply') "
            'AND (key GLOB ? OR key GLOB ?) LIMIT 1',
            (f'autonomy:{decision_id}:*', f'approved-proposal:{decision_id}:*'),
        ).fetchone() is not None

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

    @staticmethod
    def _matrix_mark(db: sqlite3.Connection, item: int) -> MatrixMark | None:
        row = db.execute('SELECT quadrant, reason, question FROM mail_matrix_items WHERE item=?', (item,)).fetchone()
        return MatrixMark(Quadrant(row[0]), row[1], row[2]) if row and row[0] else None

    @staticmethod
    def _matrix_signature(email: Email) -> str:
        return _json(similarity_key(email))

    def _save_matrix_policy(self, db: sqlite3.Connection, item: int, decision: Decision) -> None:
        db.execute('INSERT INTO mail_matrix_items (item, policy) VALUES (?, ?) '
                   'ON CONFLICT(item) DO UPDATE SET policy=excluded.policy', (item, _json(asdict(decision))))

    def _seed_quadrants(self) -> dict[str, int]:
        # Демо с живым ящиком: квадрант засеянных писем задан сценарием ролика.
        path = Path('.runtime/seed_quadrants.json')
        if not (self.settings.demo and self.demo_day is None
                and self.settings.env().get('ASSISTANT_SEED_TO') and path.is_file()):
            return {}
        return {key: int(value) for key, value in json.loads(path.read_text(encoding='utf-8')).items()}

    def _matrix_routine(self, db, triage, group, email, policy) -> bool:
        if policy.action in (Action.DIGEST, Action.IGNORE):
            return True
        proposal = self._propose_mail(email, policy)
        if not proposal or policy.source != 'rule':
            return False
        trust = self._autonomy(db).status(proposal.key)
        if not trust.enabled or trust.review_required:
            return False
        key = f'mail:{group[0]["id"]}'
        if policy.action == Action.DELEGATE:
            if normalize(triage.organization.role_of(policy.assignee, self.profile.id)) not in INTERNAL_ROLES:
                return False
            self._queue_triage(db, key, email, policy)
        elif all(allowed(triage, _email(row), proposal) for row in group):
            self._queue_reply(db, key, 'matrix_reply', email, f'Re: {email.subject}', proposal.text, self.clock())
        else:
            return False
        return True

    def _apply_mail_matrix(self, db: sqlite3.Connection) -> None:
        triage = self._triage(db)
        saved = {row['item']: row for row in db.execute('SELECT * FROM mail_matrix_items')}
        learned = dict(db.execute('SELECT signature, quadrant FROM mail_matrix_corrections'))
        demo = dict(db.execute('SELECT item, as_of FROM mail_matrix_demo'))
        today = self.demo_day or self.today()
        forced_quadrants = self._seed_quadrants()
        for group in self._mail_groups(db).values():
            first = group[0]
            item = first['id']
            if demo and item not in demo:
                continue
            if first['resolution'] and item in saved and saved[item]['quadrant']:
                mark = saved[item]
                db.executemany('UPDATE mail_matrix_items SET quadrant=?, reason=?, question=? WHERE item=? AND quadrant=0',
                               ((mark['quadrant'], mark['reason'], mark['question'], row['id']) for row in group[1:]))
                continue
            mails = [_email(row) for row in group]
            email = mails[0]
            policies = []
            for row, mail in zip(group, mails, strict=True):
                stored = saved.get(row['id'])
                policy = _decision(stored, 'policy') if stored else triage.classify(mail)
                if not stored:
                    self._save_matrix_policy(db, row['id'], policy)
                role = triage.organization.sender_role(mail, self.profile.id)
                if approval := triage._needs_approval(mail, role):
                    policy = Decision(Action.ASK, approval, 'mandatory')
                policies.append(policy)
            policy = max(policies, key=_decision_priority)
            correction = learned.get(self._matrix_signature(email))
            if forced := forced_quadrants.get(first['source_id']):
                correction = forced
            received = max(mails, key=lambda mail: mail.received.replace(
                tzinfo=mail.received.tzinfo or self.profile.timezone))
            classification_day = date.fromisoformat(demo[item]) if demo else today
            mark = classify_matrix(received, policy, triage, classification_day,
                                   Quadrant(correction) if correction else None)
            decision, resolution = policy, first['resolution']
            if resolution and mark.question:
                mark = replace(mark, question='')
            if not resolution:
                card_open = db.execute('SELECT 1 FROM mail_card_responses WHERE item=?', (item,)).fetchone()
                if card_open and (mark.question or mark.quadrant >= Quadrant.ROUTINE):
                    mark = MatrixMark(Quadrant.STRATEGIC, 'Карточка уже открыта руководителем.')
                if mark.question or mark.quadrant <= Quadrant.CRITICAL:
                    decision = replace(policy, action=Action.ASK)
                elif mark.quadrant == Quadrant.DIGEST:
                    action = Action.IGNORE if policy.action == Action.IGNORE else Action.DIGEST
                    decision, resolution = replace(policy, action=action), 'matrix_digest'
                elif self._matrix_routine(db, triage, group, email, policy):
                    resolution = 'matrix_routine'
                else:
                    mark = MatrixMark(Quadrant.CRITICAL, f'{mark.reason} Требуется решение по действию.')
                    decision = replace(policy, action=Action.ASK)
                payload = _json(asdict(decision))
                db.executemany('UPDATE mail_items SET decision=?, resolution=? WHERE id=?',
                               ((payload, resolution, row['id']) for row in group))
                if decision.action == Action.ASK and (proposal := self._propose_mail(email, policy)):
                    db.execute('INSERT OR IGNORE INTO managed_mail_proposals VALUES (?, ?)',
                               (item, _json(asdict(proposal))))
                elif resolution or policy.source == 'mandatory':
                    db.execute('DELETE FROM managed_mail_proposals WHERE item=?', (item,))
            db.executemany('UPDATE mail_matrix_items SET quadrant=?, reason=?, question=? WHERE item=?',
                           ((mark.quadrant, mark.reason, mark.question, row['id']) for row in group))

    def _correct_mail_matrix(self, db: sqlite3.Connection, item: int, quadrant: Quadrant) -> None:
        row = db.execute('SELECT * FROM mail_items WHERE id=? AND resolution IS NULL', (item,)).fetchone()
        mark = self._matrix_mark(db, item)
        if row is None or not mark or not mark.question:
            raise ValueError('Вопрос о квадранте уже закрыт.')
        email = _email(row)
        db.execute('INSERT INTO mail_matrix_corrections VALUES (?, ?) '
                   'ON CONFLICT(signature) DO UPDATE SET quadrant=excluded.quadrant',
                   (self._matrix_signature(email), quadrant))
        Corrections(db).remember_mail(self.profile.id, email, f'Квадрант почты: {quadrant.value}')
        self._mark_mail_reviewed(db, self._same_mail(db, email))
        self._event(db, 'correction', f'Уточнён квадрант · {email.subject}')
        self._apply_mail_matrix(db)

    def reset_demo_mail(self) -> int:
        if not (self.settings.demo and self.settings.mail_matrix and self.profile.id == self.settings.dataset_profile):
            raise ValueError('Сброс доступен в демо-профиле с матрицей почты.')
        emails = read_inbox(self.dataset / 'inbox.csv')
        ids = self._seed_ids()
        if ids:
            # Демо с живым ящиком: табло показывает ровно те письма, что засеяны во входящие Ивана.
            emails = [email for email in emails if email.id in ids] or emails
        if not emails:
            raise ValueError('В исходном наборе нет писем.')
        through = max(email.received.replace(tzinfo=email.received.tzinfo or self.profile.timezone) for email in emails)
        self.ingest(through, emails=emails, reset_matrix_demo=True)
        if ids:
            # Новый дубль: ответы прошлых дублей не считаются, все засеянные письма снова ждут разбора.
            with self.database() as db:
                items = [row[0] for row in db.execute('SELECT item FROM mail_matrix_demo')]
                for item in items:
                    db.execute("UPDATE mail_items SET resolution=NULL WHERE id=? AND resolution NOT IN "
                               "('matrix_routine', 'matrix_digest')", (item,))
                    for table in ('mail_card_responses', 'mail_queue_order'):
                        db.execute(f'DELETE FROM {table} WHERE item=?', (item,))
                self._apply_mail_matrix(db)
        return len(emails)

    def _seed_ids(self) -> set[str]:
        seeded = Path('.runtime/seed_mail.json')
        if not (self.settings.demo and self.demo_day is None
                and self.settings.env().get('ASSISTANT_SEED_TO') and seeded.is_file()):
            return set()
        return set(json.loads(seeded.read_text(encoding='utf-8')))

    def _replace_demo_batch(self, db, pending, day: date) -> int:
        cycle = db.execute('SELECT coalesce(max(cycle), 0) + 1 FROM mail_matrix_demo').fetchone()[0]
        db.execute('DELETE FROM mail_matrix_demo')
        count = 0
        for group in pending.values():
            for email, received_day, policy in group:
                item = db.execute(
                    'INSERT INTO mail_items (source_id, received_day, payload, decision, first_action) '
                    'VALUES (?, ?, ?, ?, ?) ON CONFLICT(source_id) DO UPDATE SET received_day=excluded.received_day, '
                    'payload=excluded.payload, decision=excluded.decision, first_action=excluded.first_action, '
                    'resolution=NULL RETURNING id',
                    (email.id, received_day.isoformat(), _json(asdict(email)), _json(asdict(policy)), policy.action),
                ).fetchone()[0]
                for table in ('managed_mail_proposals', 'mail_card_responses', 'mail_queue_order', 'mail_matrix_items',
                              'mail_leader_reviews'):
                    db.execute(f'DELETE FROM {table} WHERE item=?', (item,))
                db.execute('DELETE FROM telegram_deliveries WHERE key=?', (f'mail:{item}',))
                db.execute('DELETE FROM mail_matrix_corrections WHERE signature=?', (self._matrix_signature(email),))
                db.execute('INSERT INTO mail_matrix_demo VALUES (?, ?, ?)', (item, day.isoformat(), cycle))
                self._save_matrix_policy(db, item, policy)
                count += 1
        return count

    def ingest(self, through: datetime | None = None, *, emails: list[Email] | None = None,
               reserve_telegram: bool = False, demo_proposals: dict[str, MailDecision] | None = None,
               reset_matrix_demo: bool = False) -> int:
        if (reserve_telegram or demo_proposals or reset_matrix_demo) and (not self.settings.demo or emails is None):
            raise ValueError('Резервирование карточек доступно только для выбранных писем демо.')
        cutoff = through or self.clock()
        inserted = 0
        outside_demo_week = 0
        demo_start = self.demo_day - timedelta(days=self.demo_day.weekday()) if self.demo_day else None
        with self.database() as db:
            if (emails is None and self.settings.demo and self.settings.mail_matrix
                    and db.execute('SELECT 1 FROM mail_matrix_demo LIMIT 1').fetchone()):
                return 0
            mailbox = self._mailbox() if emails is None else None
            if mailbox:
                prior = db.execute('SELECT validity, uid, since FROM imap_cursors WHERE mailbox=?',
                                   (mailbox.key,)).fetchone()
                cursor = Cursor(prior[0], prior[1], datetime.fromisoformat(prior[2])) if prior else None
                emails, checkpoint = mailbox.poll(cursor, self.clock(), cutoff)
            snapshot = self.dataset_view() if emails is None else None
            entries = snapshot.inbox() if snapshot is not None else emails
            known = set() if reset_matrix_demo else {row[0] for row in db.execute('SELECT source_id FROM mail_items')}
            triage = self._triage(db, with_provider=True)
            pending = {}
            for email in entries:
                received = email.received
                if received.tzinfo is None:
                    received = received.replace(tzinfo=self.profile.timezone)
                received = received.astimezone(self.profile.timezone)
                if email.id not in known and received <= cutoff:
                    known.add(email.id)
                    with track(self, 'mail', mail_decision_id(email)):
                        decision = triage.classify(email)
                    pending.setdefault(mail_key(email), []).append((email, received.date(), decision))
            with db:
                db.execute('BEGIN IMMEDIATE')
                if reset_matrix_demo:
                    inserted = self._replace_demo_batch(db, pending, cutoff.astimezone(self.profile.timezone).date())
                    pending.clear()
                if snapshot is not None and snapshot.is_snapshot:
                    by_id = {email.id: email for email in entries}
                    for row in db.execute('SELECT * FROM mail_items').fetchall():
                        old = _email(row)
                        current = by_id.get(old.id)
                        if (current is not None and current.from_email == old.from_email
                                and not old.imap and current != old):
                            db.execute('UPDATE mail_items SET received_day=?, payload=? WHERE id=?',
                                       (current.received.date().isoformat(), _json(asdict(current)), row['id']))
                existing = self._mail_groups(db)
                reviewed = {row[0] for row in db.execute('SELECT item FROM mail_leader_reviews')}
                autonomy = self._autonomy(db) if pending else None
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
                        if (finished is not None and finished['resolution'] in (
                            'corrected', 'autonomous', 'matrix_routine', 'matrix_digest',
                        )
                                and chosen.source == 'mandatory'):
                            finished = None
                            upgraded = True
                        elif finished is not None or _decision_priority(chosen) <= _decision_priority(prior):
                            chosen = prior
                        else:
                            upgraded = True
                    proposal = (self._propose_mail(email, chosen)
                                if self.settings.managed_mail and not self.settings.mail_matrix else None)
                    if proposal is not None:
                        chosen = replace(chosen, action=Action.ASK)
                    payload = _json(asdict(chosen))
                    if upgraded:
                        db.executemany('UPDATE mail_items SET decision=?, resolution=NULL WHERE id=?',
                                       ((payload, row['id']) for row in previous))
                        db.executemany('DELETE FROM managed_mail_proposals WHERE item=?',
                                       ((row['id'],) for row in previous))
                        db.execute('DELETE FROM telegram_deliveries WHERE key=?', (f'mail:{previous[0]["id"]}',))
                    resolution = finished['resolution'] if finished is not None else None
                    execution = (autonomy.execution(mail_decision_id(email))
                                 if resolution is None and not self.settings.mail_matrix else None)
                    if execution is not None and (chosen.source != 'mandatory' or execution[1] == 'approved_proposal'):
                        resolution = execution[1]
                    proposal_saved = bool(previous)
                    leader_reviewed = any(row['id'] in reviewed for row in previous)
                    for new, received_day, original in group:
                        cursor = db.execute(
                            'INSERT OR IGNORE INTO mail_items '
                            '(source_id, received_day, payload, decision, first_action, resolution) VALUES (?, ?, ?, ?, ?, ?)',
                            (new.id, received_day.isoformat(), _json(asdict(new)), payload,
                             Action.ASK if proposal is not None else original.action,
                             resolution),
                        )
                        if cursor.rowcount:
                            inserted += 1
                            # The fixed replay imports the full archive, while its event feed covers the customer week.
                            if demo_start and not demo_start <= received_day <= self.demo_day:
                                outside_demo_week += 1
                            if leader_reviewed:
                                db.execute('INSERT INTO mail_leader_reviews VALUES (?)', (cursor.lastrowid,))
                            if self.settings.mail_matrix:
                                self._save_matrix_policy(db, cursor.lastrowid, original)
                            elif not previous and resolution is None:
                                if proposal is not None and not proposal_saved:
                                    db.execute('INSERT INTO managed_mail_proposals VALUES (?, ?)',
                                               (cursor.lastrowid, _json(asdict(proposal))))
                                    proposal_saved = True
                                elif proposal is None and new.id == email.id:
                                    self._queue_triage(db, f'mail:{cursor.lastrowid}', email, chosen)
                if self.settings.mail_matrix:
                    self._apply_mail_matrix(db)
                self._sync_mail_copies(db)
                if reserve_telegram or demo_proposals:
                    groups = self._mail_groups(db)
                    for email in emails:
                        group = groups.get(mail_key(email))
                        if not group:
                            continue
                        item = group[0]['id']
                        override = (demo_proposals or {}).get(email.id)
                        if override and not any(row['resolution'] for row in group):
                            if not all(allowed(triage, _email(row), override) for row in group):
                                raise ValueError(f'Недопустимое действие для письма {email.id}.')
                            for row in group:
                                decision = replace(_decision(row), action=Action.ASK)
                                db.execute('UPDATE mail_items SET decision=? WHERE id=?',
                                           (_json(asdict(decision)), row['id']))
                            db.execute('INSERT INTO managed_mail_proposals VALUES (?, ?) '
                                       'ON CONFLICT (item) DO UPDATE SET payload=excluded.payload',
                                       (item, _json(asdict(override))))
                        if reserve_telegram:
                            db.execute('INSERT OR IGNORE INTO telegram_deliveries VALUES (?)', (f'mail:{item}',))
                if mailbox:
                    if prior:
                        db.execute('UPDATE imap_cursors SET validity=?, uid=? '
                                   'WHERE mailbox=? AND validity=? AND uid=?',
                                   (checkpoint.validity, checkpoint.uid, mailbox.key, prior[0], prior[1]))
                    else:
                        db.execute('INSERT OR IGNORE INTO imap_cursors VALUES (?, ?, ?, ?)',
                                   (mailbox.key, checkpoint.validity, checkpoint.uid, checkpoint.since.isoformat()))
                if in_week := inserted - outside_demo_week:
                    self._event(db, 'mail_processed', f'Письма разобраны · {in_week}')
            materialize(db, self.directory)
        if self.settings.managed_mail and not reset_matrix_demo:
            self._process_managed_mail()
        return inserted

    def plan(self, today: date | None = None) -> tuple[MorningPlan, dict[str, int]]:
        today = today or self.today()
        cutoff = datetime.combine(today, self.profile.morning_at, self.profile.timezone)
        if self._mailbox() is None:
            self.ingest(cutoff if self.settings.demo else min(cutoff, self.clock()))
        with self.registry() as registry:
            tasks = registry.assignments(today)
        with self.database() as db:
            rows = db.execute("SELECT * FROM mail_items WHERE resolution IS NULL "
                              "OR resolution IN ('matrix_digest', 'matrix_reviewed_digest') "
                              'ORDER BY id').fetchall()
            mail = [(_email(row), replace(_decision(row), action=Action.DIGEST)
                     if row['resolution'] == 'matrix_reviewed_digest' else _decision(row)) for row in rows]
            plan = self._build_plan(today, db, mail, tasks)
            ids = {row['source_id']: row['id'] for row in rows}
        return plan, ids

    def _calendar_events(self, db, start: datetime, end: datetime) -> tuple[Event, ...]:
        remote = self._calendar()
        extra = tuple(event for (content,) in db.execute(
            "SELECT content FROM artifacts WHERE folder='calendar' AND kind IN ('followup', 'protected', 'strategy') "
            'AND (? OR key NOT IN (SELECT artifact FROM caldav_deliveries))', (remote is None,),
        ) for event in parse_calendar(content.decode('utf-8-sig'), self.profile.timezone))
        events = remote.events(start, end, self.profile.timezone) if remote else self.dataset_view().calendar(
            self.profile.timezone
        )
        return tuple(event for event in dict.fromkeys((*extra, *events)) if event.start < end and event.end >= start)

    def _week_blocks(self, db, week: date) -> tuple[CalendarBlock, ...]:
        first, last = week_bounds(week)
        start = datetime.combine(first, time.min, self.profile.timezone)
        end = datetime.combine(last + timedelta(days=1), time.min, self.profile.timezone)
        org = self.organization()
        employees = {}
        for selector in self.profile.calendar_protection.employees:
            person = org.resolve(selector) or org.resolve(selector.partition('@')[0])
            name = person.name if person else selector
            employees.setdefault(normalize(name), (selector, name))
        return propose(self.profile, self.clock().astimezone(self.profile.timezone), week,
                       self._calendar_events(db, start, end), tuple(employees.values()))

    def protected_proposals(self, week: date) -> tuple[CalendarBlock, ...]:
        with self.database() as db:
            return self._week_blocks(db, week)

    @staticmethod
    def protection_key(blocks: tuple[CalendarBlock, ...]) -> str:
        return hashlib.sha256(_json([asdict(block) for block in blocks]).encode()).hexdigest()[:12]

    def reserve_protection(self, week: date, expected: str) -> int:
        with self.database() as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                receipt = f'protected:{week}:{expected}'
                if self._telegram_sent(db, receipt):
                    return 0
                proposals = self._week_blocks(db, week)
                if not proposals or self.protection_key(proposals) != expected:
                    raise ValueError('Свободные слоты изменились. Откройте предложение заново через /protect.')
                org = self.organization()
                for block in proposals:
                    address = self._address(block.employee, org) if block.employee else None
                    queue_event(db, f'protected:{block.start.isoformat()}:{block.category}', block.title,
                                block.start, block.end, self.clock(), 'protected',
                                (address,) if address else (), category=block.category)
                db.execute('INSERT INTO telegram_deliveries VALUES (?)', (receipt,))
                self._event(db, 'calendar_protected', f'Блоков записано · {len(proposals)}')
            materialize(db, self.directory)
        return len(proposals)

    def validate_meeting_slot(self, db, start: datetime, end: datetime, *, extra=()) -> None:
        start, end = (value.astimezone(self.profile.timezone) for value in (start, end))
        last = end.date() + timedelta(days=7)
        events = self._calendar_events(db, datetime.combine(start.date(), time.min, self.profile.timezone),
                                       datetime.combine(last + timedelta(days=1), time.min, self.profile.timezone))
        blocked = (*fixed_blocks(self.profile, start.date(), last), *extra)
        protected = (*blocked, *(event for event in events if protected_kind(event)
                                 or set(event.categories).intersection(self.profile.protected_categories)))
        if not overlaps(start, end, protected):
            return
        alternative = first_free(self.profile, max(start, self.clock()), end - start, (*events, *blocked), last_day=last)
        when = (f' Предлагаю {day_label(alternative.date())}, {alternative:%H:%M}–'
                f'{alternative + (end - start):%H:%M}.' if alternative else ' Свободного времени на неделю нет.')
        raise SlotConflict(f'Время {day_label(start.date())}, {start:%H:%M} занято.{when}')

    def _build_plan(self, today, db, triaged, assignments) -> MorningPlan:
        snapshot = self.dataset_view()
        start = datetime.combine(today, time.min, self.profile.timezone)
        extra = self._calendar_events(db, start, start + timedelta(days=1))
        archive = self._protocol_archive()
        plan = build_plan(today, self.profile, None, snapshot.tasks(), triaged,
                          assignments=assignments, extra_events=extra, organization=self.organization(),
                          protocols=tuple(read_protocols(archive)) if archive.is_dir() else ())
        config = self.profile.calendar_protection
        return replace(plan, protection_offered=bool(
            config.strategy_minutes or config.one_on_one_minutes or self.profile.protected_slots
        ))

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
                    **({'reply_key': reply_key(email, draft)} if pending and ADDRESS.fullmatch(email.reply_address)
                       else {}),
                    **({'resolution': finished['resolution']} if finished is not None else {}),
                    **({'assignee': decision.assignee.name} if decision.assignee else {}),
                    'can_delegate': pending and row is not None,
                    'can_reply': (row is not None and bool(ADDRESS.fullmatch(email.reply_address))
                                  and not (finished is not None and finished['resolution'] == 'reply')
                                  and not self._has_proposed_reply(db, email)),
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
        local_sources = tuple(source for row in approved for source in
                              protocol_sources(f'telegram/protocol-{row["id"]}.txt', row['body'], row['meeting_day']))
        with self.chat_memory() as memory:
            search_query = question
            if len(question.split()) <= 5:
                earlier = next((turn['body'] for turn in reversed(history) if turn['role'] == 'user'), '')
                search_query = f'{question}\n{earlier}'
            hits = memory.search(self.profile, search_query, 5, kinds=('summary', 'transcript'), extra=local_sources)
        snapshot = self.dataset_view().tasks()
        people = {person.id: person.name for person in self.organization().people}
        return {
            'profile': {key: getattr(self.profile, key) for key in (
                'name', 'goals', 'style', 'timezone', 'expense_limit_rub',
                'never_without_confirmation', 'allowed_without_confirmation',
            )},
            'date': plan.today,
            'day_plan': self._chat_day_plan(plan),
            'mail': mail, 'tasks': [{'id': task.id, 'title': task.title, 'owner': task.owner,
                                     'due': task.due, 'overdue': task.overdue_by_date(today)}
                                    for task in snapshot if task.active],
            'assignments': [{'id': task.id, 'title': task.title, 'owner': people.get(task.owner, task.owner),
                             'deadline': task.deadline, 'overdue': task.overdue(today),
                             'source': _chat_source(task.mentions[-1].source)} for task in assignments if task.active],
            'protocols': [{**_chat_source(hit.source), 'kind': hit.source.kind, 'fragment': hit.source.fragment}
                          for hit in hits if hit.score > 0],
            'history': history,
            'people': people,
            'routes': {key: person.id for key, person in routes.items()},
        }

    def _chat_day_plan(self, plan: MorningPlan) -> dict:
        return {
            **{key: [_chat_event(event) for event in getattr(plan, key)] for key in ('meetings', 'protected')},
            'conflicts': [{'protected': block.title, 'meeting': event.title, 'start': event.start}
                          for block, event in plan.conflicts],
            'commitments': [{'title': item.title, 'due': item.due, 'overdue': item.due < plan.today,
                             'promised': item.promised, 'source': _chat_source(item.source), 'reminder': item.line()}
                            for item in plan.commitments],
            'meeting_reminders': [
                {'key': item.key, 'meeting': _chat_event(item.event), 'task': item.task_title,
                 'owner': item.owner, 'due': item.due, 'basis': item.basis} for item in plan.meeting_reminders
                if self.settings.demo or item.event.start >= self.clock()
            ],
        }

    def confirm_mail_offer(self, key: str) -> str:
        with self.database() as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                triage = self._triage(db)
                for email, row, decision, _, finished in self._mail_for_chat(db, self.today(), triage):
                    if finished is not None or decision.action != Action.ASK or not ADDRESS.fullmatch(email.reply_address):
                        continue
                    draft = reply_draft(email, decision)
                    if reply_key(email, draft) != key:
                        continue
                    if row is not None:
                        item = self._same_mail(db, email)[0]['id']
                        saved = db.execute('SELECT payload FROM mail_card_responses WHERE item=?', (item,)).fetchone()
                        if saved and json.loads(saved[0])['revision'] > 1:
                            raise ValueError('Открой обновлённую карточку письма и отправь ответ из неё.')
                    queue_key = f'mail-offer:{reply_key(email, "")}'
                    if not db.execute('SELECT 1 FROM artifacts WHERE key=?', (queue_key,)).fetchone():
                        self._queue_reply(db, queue_key, 'mail_reply', email, f'Re: {email.subject}',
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
        if action.kind != 'reply' or not action.body or len(action.body) > 6000 or not ADDRESS.fullmatch(email.reply_address):
            raise ValueError('Не удалось подготовить ответ к этому письму.')
        if any(entry['resolution'] == 'reply' for entry in group) or self._has_proposed_reply(db, email):
            raise ValueError('Ответ на эту группу уже поставлен в очередь.')
        label = 'Сохранить черновик' if self._reply_is_draft(email) else 'Ответить'
        return (ChatAction('reply', email.id, body=action.body),
                f'{label} · {email.reply_address}\nТема · Re: {subject}\n\n{action.body}')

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
        original = self._mail_proposal(db, row['id'])
        if original is not None and row['resolution'] is None:
            self._record_proposal_feedback(db, email, original, Feedback.EDITED)
        self._queue_reply(db, f'chat-reply:{item}', 'mail_reply', email, f'Re: {email.subject}',
                   action.body, self.clock())
        db.executemany("UPDATE mail_items SET resolution='reply' WHERE id=?",
                       ((entry['id'],) for entry in self._same_mail(db, email)))
        self._event(db, 'mail_decision', f'Ответ подтверждён · {email.subject}')
        return 'Ответ поставлен в локальную очередь Outlook.'

    def _mail_row(self, db: sqlite3.Connection, item: int) -> sqlite3.Row:
        row = db.execute('SELECT * FROM mail_items WHERE id=?', (item,)).fetchone()
        if row is None or _decision(row).action != Action.ASK:
            raise ValueError('Решение уже принято или письмо недоступно.')
        group = self._same_mail(db, _email(row))
        if any(entry['resolution'] for entry in group):
            raise ValueError('Решение уже принято или письмо недоступно.')
        mark = self._matrix_mark(db, group[0]['id']) if self.settings.mail_matrix else None
        if mark and mark.question:
            raise ValueError('Сначала уточните квадрант письма.')
        return row

    def _same_mail(self, db: sqlite3.Connection, email: Email) -> list[sqlite3.Row]:
        return self._mail_groups(db).get(mail_key(email), [])

    @staticmethod
    def _mark_mail_reviewed(db: sqlite3.Connection, group: list[sqlite3.Row]) -> None:
        db.executemany('INSERT OR IGNORE INTO mail_leader_reviews VALUES (?)', ((row['id'],) for row in group))

    @staticmethod
    def _save_card_response(db: sqlite3.Connection, item: int, response: MailResponse) -> None:
        db.execute('INSERT INTO mail_card_responses VALUES (?, ?) '
                   'ON CONFLICT(item) DO UPDATE SET payload=excluded.payload', (item, _json(asdict(response))))

    def _assignment_response(self, person: Person, text: str, *,
                             due: datetime | date | None = None, as_written: bool = False) -> MailResponse:
        deadline = response_deadline(self.clock(), self.profile.timezone, due)
        brief = text if as_written else self.style_profile().draft_assignment(text, name=person.name.split()[0])
        local = deadline.astimezone(self.profile.timezone)
        return MailResponse(f'{brief}\nЖду ответ до {local:%d.%m.%Y, %H:%M}.', assignee=person.id,
                            due=deadline.isoformat())

    def _card(self, db: sqlite3.Connection, item: int, *, group=None, persist: bool = True) -> MailCard:
        row = db.execute('SELECT * FROM mail_items WHERE id=?', (item,)).fetchone()
        if row is None:
            raise ValueError('Письмо недоступно.')
        group = group if group is not None else self._same_mail(db, _email(row))
        row = group[0]
        email, decision, item = _email(row), _decision(row), row['id']
        saved = db.execute('SELECT payload FROM mail_card_responses WHERE item=?', (item,)).fetchone()
        if saved:
            payload = json.loads(saved[0])
            payload['cc'] = tuple(payload['cc'])
            response = MailResponse(**payload)
        else:
            response = None
        if response is None or not response.finished:
            self._mail_row(db, item)
        category = category_key(email.category) or 'входящие'
        managed = self._mail_proposal(db, item)
        proposal = managed or MailDecision(
            DecisionKey('reply', f'internal:{category}'), reply_draft(email, decision),
        )
        proposal = self._remembered_mail_proposal(db, email, proposal)
        if response is None:
            if proposal.key.kind == 'delegate':
                person = self._assignee(db, proposal.key.assignee)
                response = self._assignment_response(person, proposal.text, due=proposal.respond_by,
                                                     as_written=proposal.as_written)
            else:
                text = (self.mail_proposal_preview(email, proposal)
                        if managed or proposal.as_written else proposal.text)
                response = MailResponse(text)
            if persist:
                self._save_card_response(db, item, response)
        trust = self._autonomy(db).status(proposal.key)
        triage = self._triage(db)
        review = (trust.enabled and trust.review_required
                  and all(allowed(triage, _email(copy), proposal) for copy in group))
        preferred, cycle = False, 0
        if self.settings.mail_matrix:
            policy = db.execute('SELECT policy FROM mail_matrix_items WHERE item=?', (item,)).fetchone()
            preferred = bool(policy and _decision(policy, 'policy').action in (Action.DIGEST, Action.IGNORE)
                             and decision.source != 'mandatory')
            demo = db.execute('SELECT cycle FROM mail_matrix_demo WHERE item=?', (item,)).fetchone()
            cycle = demo[0] if demo else 0
        return MailCard(item, email, decision, len(group), proposal, response, review, preferred, cycle)

    def mail_card(self, item: int) -> MailCard:
        with self.database() as db, db:
            db.execute('BEGIN IMMEDIATE')
            return self._card(db, item)

    @staticmethod
    def _current_card(card: MailCard, revision: int) -> None:
        if card.response.revision != revision:
            raise ValueError('Карточка обновилась. Проверь новый текст.')
        if card.response.finished:
            raise ValueError('Решение уже принято.')

    def revise_mail_card(self, item: int, revision: int, text: str, note: str,
                         add_cc: tuple[str, ...] = (), remove_cc: tuple[str, ...] = ()) -> MailCard:
        if not text.strip():
            raise ValueError('Нужен текст ответа или поручения.')
        with self.database() as db, db:
            db.execute('BEGIN IMMEDIATE')
            card = self._card(db, item)
            self._current_card(card, revision)
            organization = self.organization()
            if card.response.assignee and (add_cc or remove_cc):
                raise ValueError('Копию можно добавить к ответу на письмо. Сейчас в карточке поручение.')
            cc = dict.fromkeys(card.response.cc)
            for selectors, add in ((add_cc, True), (remove_cc, False)):
                for selector in selectors:
                    address = self._address(selector.strip(), organization)
                    if address is None:
                        raise ValueError(f'Уточни, кого поставить в копию: {selector}. Укажи полное имя или адрес.')
                    address = address.casefold()
                    if add and address != card.mail.reply_address.casefold():
                        cc[address] = None
                    elif not add:
                        cc.pop(address, None)
            if len(cc) > 4 or any(len(address) > 120 for address in cc):
                raise ValueError('В копию можно поставить до четырёх адресатов с адресами до 120 символов.')
            due = card.response.due
            if due and (deadline := re.search(r'^Жду ответ до (\d{2}\.\d{2}\.\d{4}, \d{2}:\d{2})\.',
                                               text, re.M)):
                try:
                    local = datetime.strptime(deadline[1], '%d.%m.%Y, %H:%M')
                except ValueError as exc:
                    raise ValueError('Проверь дату и время в строке «Жду ответ до».') from exc
                due = local.replace(tzinfo=self.profile.timezone).isoformat()
            response = replace(card.response, text=text, note=note, cc=tuple(cc), revision=revision + 1,
                               edited=True, due=due)
            self._record_proposal_feedback(db, card.mail, card.proposal, Feedback.EDITED)
            self._save_card_response(db, card.item, response)
            return replace(card, response=response)

    def delegate_mail_card(self, item: int, revision: int, selector: str) -> MailCard:
        with self.database() as db, db:
            db.execute('BEGIN IMMEDIATE')
            card = self._card(db, item)
            self._current_card(card, revision)
            person = self._assignee(db, selector)
            if person.id == self.profile.id:
                raise ValueError('Выбери другого сотрудника из оргструктуры.')
            if card.response.assignee == person.id:
                return card
            email = card.mail
            task = f'Разобраться с письмом «{email.subject}» от {email.from_name} и сообщить результат.\n\n{email.body}'
            response = self._assignment_response(person, task)
            response = replace(response, revision=revision + 1, note=f'поручить {person.name}')
            self._record_proposal_feedback(db, email, card.proposal, Feedback.EDITED)
            self._save_card_response(db, card.item, response)
            return replace(card, response=response)

    def finish_mail_card(self, item: int, revision: int, *, skip: bool = False) -> MailCard:
        with self.database() as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                card = self._finish_mail_card(db, item, revision, skip=skip)
            materialize(db, self.directory)
        return card

    def _finish_mail_card(self, db: sqlite3.Connection, item: int, revision: int, *, skip: bool = False) -> MailCard:
        card = self._card(db, item)
        response, email = card.response, card.mail
        if not response.finished:
            self._current_card(card, revision)
            group = self._same_mail(db, email)
            managed = self._mail_proposal(db, card.item)
            now = self.clock()
            draft = False
            if skip:
                if managed:
                    self._record_proposal_feedback(db, email, card.proposal, Feedback.CANCELLED)
                resolution = 'matrix_reviewed_digest' if card.digest_preferred and not response.edited else 'reject'
            else:
                if response.revision == 1:
                    self._record_proposal_feedback(db, email, card.proposal, Feedback.CONFIRMED)
                    if managed and card.proposal.amount_kopecks is not None and all(
                        allowed(self._triage(db), _email(copy), card.proposal) for copy in group
                    ):
                        record_expense(db, self.profile.id, email, card.proposal.amount_kopecks,
                                       self.profile.expense_limit_rub)
                queue_key = f'approved-proposal:{mail_decision_id(email)}:1'
                if card.cycle and self.demo_mail_enabled():
                    queue_key += f':demo:{card.cycle}'
                if response.assignee:
                    person = self._assignee(db, response.assignee)
                    queue_mail(db, queue_key, 'approved_assignment', (f'{person.id}@company.example',),
                               f'Поручение: {email.subject}', response.text, now)
                    self._followup(db).start(queue_key, email.subject.strip() or 'Входящее письмо',
                                             person.id, person.name.split()[0],
                                             due=datetime.fromisoformat(response.due))
                    resolution = 'delegate'
                else:
                    if not ADDRESS.fullmatch(email.reply_address):
                        raise ValueError('В письме нет адреса для ответа.')
                    draft = self._queue_reply(db, queue_key, 'approved_reply' if managed else 'mail_reply', email,
                                              f'Re: {email.subject}', response.text, now, cc=response.cc)
                    resolution = 'approved_proposal' if managed else 'reply'
            response = replace(response, finished=now.astimezone(self.profile.timezone).strftime('%H:%M'),
                               skipped=skip, draft=draft)
            self._save_card_response(db, card.item, response)
            db.executemany('UPDATE mail_items SET resolution=? WHERE id=?',
                           ((resolution, row['id']) for row in group))
            self._event(db, 'mail_decision', f'{resolution} · {email.subject}')
            card = replace(card, response=response)
        return card

    def remember_mail_card(self, item: int, revision: int, remember: bool) -> MailCard:
        with self.database() as db, db:
            db.execute('BEGIN IMMEDIATE')
            card = self._card(db, item)
            response = card.response
            if not response.finished or response.skipped or not response.edited or revision != response.revision:
                raise ValueError('Сохранение для этой карточки недоступно.')
            if response.remembered is not None:
                return card
            if remember:
                email, proposal, text = card.mail, card.proposal, response.text
                if response.assignee:
                    key = DecisionKey('delegate', category_key(email.category) or 'входящие', response.assignee)
                    if key != proposal.key:
                        proposal = MailDecision(key, text)
                    due = datetime.fromisoformat(response.due).astimezone(self.profile.timezone)
                    text = text.removesuffix(f'\nЖду ответ до {due:%d.%m.%Y, %H:%M}.')
                if text.strip():
                    db.execute('INSERT INTO mail_card_templates VALUES (?, ?) '
                               'ON CONFLICT(key) DO UPDATE SET body=excluded.body',
                               (self._mail_template_key(email, proposal), text))
                Corrections(db).remember_mail(self.profile.id, email, response.note)
            response = replace(response, remembered=remember)
            self._save_card_response(db, card.item, response)
            return replace(card, response=response)

    def resolve_mail(self, item: int, outcome: str, route: str = '') -> str:
        proposal = self.mail_proposal(item)
        if proposal is not None and outcome in ('approve', 'edit', 'delegate'):
            with self.database() as db:
                email = _email(self._mail_row(db, item))
                revised = proposal
                if outcome == 'edit':
                    revised = replace(proposal, text=route.strip(), amount_kopecks=None)
                elif outcome == 'delegate':
                    person = self._assignee(db, route)
                    revised = MailDecision(DecisionKey('delegate', category_key(email.category) or 'входящие', person.id),
                                           f'{email.subject}\n\n{email.body}')
            feedback = Feedback.CONFIRMED if outcome == 'approve' else Feedback.EDITED
            result = self._queue_proposed_mail(email, (revised,), feedback=feedback, item=item, original=proposal)
            if result is None:
                raise ValueError('Решение уже принято или письмо недоступно.')
            return result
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
        proposal = self._mail_proposal(db, item)
        if proposal is not None and outcome != 'approve':
            feedback = Feedback.CANCELLED if outcome == 'reject' else Feedback.EDITED
            self._record_proposal_feedback(db, email, proposal, feedback)
        key = f'manual-mail:{item}'
        if outcome == 'delegate':
            assignee = self._assignee(db, route)
            result = f'Делегировано · {assignee.name}'
            self._queue_triage(db, key, email, Decision(Action.DELEGATE, result, 'leader', assignee))
        elif outcome in ('approve', 'reject'):
            result = 'Запрос утверждён руководителем.' if outcome == 'approve' else 'Запрос отклонён руководителем.'
            if ADDRESS.fullmatch(email.reply_address):
                self._queue_reply(db, key, 'mail_decision', email, email.subject, result, self.clock())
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
                original = self._mail_proposal(db, item)
                if original is not None:
                    self._record_proposal_feedback(db, email, original, Feedback.EDITED)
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
                self._mark_mail_reviewed(db, group)
                payload = _json(asdict(decision))
                db.executemany('UPDATE mail_items SET decision=?, resolution=? WHERE id=?',
                               ((payload, 'corrected' if decision.action != Action.ASK else None, row['id'])
                                for row in group))
                self._queue_triage(db, f'corrected-mail:{item}', email, decision)
                self._sync_mail_copies(db)
                self._event(db, 'correction', f'Сохранена правка · {email.subject}')
            materialize(db, self.directory)
        return rule

    def stage_protocol(self, source: str, body: str, ended_at: datetime, recipients: tuple[str, ...], *,
                       announced: bool = False, leader_absent: bool = False,
                       scenario_pause: float | None = None) -> Draft:
        if not source.strip():
            raise ValueError('Укажите идентификатор встречи.')
        if leader_absent:
            source = ABSENT_SOURCE + source
        if ended_at.tzinfo is None:
            ended_at = ended_at.replace(tzinfo=self.profile.timezone)
        if ended_at > self.clock():
            raise ValueError('Укажите фактическое время окончания встречи, не в будущем.')
        if not body.strip() or len(body) > 100_000:
            raise ValueError('Текст протокола должен содержать от 1 до 100 000 символов.')
        if (not recipients and not source.startswith((WRAPUP_SOURCE_PREFIX, ABSENT_SOURCE))
                or any(not ADDRESS.fullmatch(address) for address in recipients)):
            raise ValueError('Укажите адреса участников встречи.')
        with self.database() as db, db:
            db.execute('BEGIN IMMEDIATE')
            existing = db.execute('SELECT * FROM drafts WHERE source=?', (source,)).fetchone()
            if existing:
                return self._draft(existing)
            if source.startswith(ABSENT_SOURCE):
                body = personal_protocol(body, self.profile.name)
            body = apply_rules(body.strip(), Corrections(db).protocol_rules(self.profile.id)).strip()
            self._check_protocol(body)
            ended = ended_at.astimezone(UTC)
            ready = self.clock().astimezone(UTC)
            cursor = db.execute(
                'INSERT INTO drafts (source, body, ended_at, ready_at, meeting_day, recipients, announced) '
                'VALUES (?, ?, ?, ?, ?, ?, ?)',
                (source, body, ended.isoformat(), ready.isoformat(),
                 ended_at.astimezone(self.profile.timezone).date().isoformat(), _json(recipients), announced),
            )
            elapsed = (ready - ended).total_seconds()
            detail = (f'Черновик протокола готов · {ru_number(scenario_pause)} с (пауза сценария)'
                      if scenario_pause is not None else f'Черновик протокола готов за {ru_number(round(elapsed, 1))} с')
            self._event(db, 'protocol_ready', detail)
            return Draft(cursor.lastrowid, body, 1, 'draft', source.startswith(ABSENT_SOURCE))

    def recording_draft(self, recording_id: str) -> Draft | None:
        with self.database() as db:
            row = db.execute('SELECT * FROM drafts WHERE source=?',
                             (f'{RECORDING_SOURCE_PREFIX}{recording_id}',)).fetchone()
            return self._draft(row) if row else None

    def _save_recording_approval(self, source: str, body: str) -> None:
        recording_id = source.removeprefix(RECORDING_SOURCE_PREFIX)
        if recording_id == source or not re.fullmatch(r'[a-f0-9]{32}', recording_id):
            return
        from .meeting_protocol import atomic_write

        try:
            atomic_write(self.directory / 'recordings' / recording_id / 'approved-Summary.txt', body + '\n')
        except FileNotFoundError:
            pass  # The recording may have been deleted after its draft was published.
        except OSError as exc:
            LOG.warning('Не сохранена копия утверждённого протокола %s (%s)', recording_id, type(exc).__name__)

    def stage_meeting_wrapup(self, meeting_id: str, wrapup: Wrapup, ended_at: datetime,
                             recipients: tuple[str, ...], *, leader_absent: bool = False) -> Draft:
        if not meeting_id.strip():
            raise ValueError('Укажите идентификатор встречи.')
        return self.stage_protocol(f'{WRAPUP_SOURCE_PREFIX}{meeting_id}', wrapup.protocol, ended_at, recipients,
                                   leader_absent=leader_absent)

    def import_meeting_outbox(self, root: Path) -> None:
        if not root.is_dir():
            return
        with self.database() as db:
            imported = {row['source'] for row in db.execute('SELECT source FROM drafts')}
        for request in sorted(root.glob('*/telegram-approval.json')):
            source = f'{WRAPUP_SOURCE_PREFIX}{request.parent.name}'
            if source in imported:
                continue
            try:
                data = json.loads(request.read_text(encoding='utf-8'))
                if data['type'] != 'protocol.approval_requested' or data['profile_id'] != self.profile.id:
                    continue
                absent = data.get('leader_absent') is True
                if data.get('demo', False) != self.settings.demo or (absent and ABSENT_SOURCE + source in imported):
                    continue
                self.stage_protocol(source, data['protocol'], datetime.fromisoformat(data['ended_at']),
                                    tuple(data.get('recipients', ())), leader_absent=absent)
            except (ValueError, KeyError, TypeError, OSError):
                # One malformed recording request must not hold up the others.
                continue

    def meeting_request(self, meeting_id: str, request: str, action: str, selector: str = '',
                        due: date | None = None) -> str:
        request = ' '.join(request.split())[:1000]
        key = hashlib.sha256(f'{meeting_id}\0{normalize(request)}'.encode()).hexdigest()[:24]
        today = self.clock().astimezone(self.profile.timezone).date()
        with self.database() as db, Registry(db, self.profile, HashEmbeddings()) as registry:
            with db:
                db.execute('BEGIN IMMEDIATE')
                existing = db.execute('SELECT answer FROM meeting_requests WHERE key=?', (key,)).fetchone()
                if existing:
                    answer = existing['answer']
                else:
                    answer, notice, needs_decision = 'Уточню у руководителя.', f'Вопрос со встречи\n{request}', True
                    candidate = self._meeting_task(registry, selector, today) if selector else None
                    if candidate is not None:
                        title, owner, task_due = candidate
                        triage = self._triage(db)
                        person = triage.organization.resolve(owner)
                        if action == 'deadline' and task_due is not None:
                            answer, notice, needs_decision = f'Срок по реестру — {task_due:%d.%m.%Y}.', '', False
                        elif (action in self.profile.meeting_promises and due is not None and due >= today
                              and person and person.id != self.profile.id
                              and normalize(triage.organization.role_of(person, self.profile.id)) in INTERNAL_ROLES
                              and self._meeting_reminder_allowed(triage, title, person)):
                            task_title = f'Напомнить исполнителю о задаче «{title}»'
                            file = f'meeting/promise-{key}.txt'
                            source = Source(file, 'summary', 'Обещания помощника', today.isoformat(), 'L1', task_title)
                            mention = Mention(task_title, self.profile.id, due, None, False, source)
                            registry.approve(Protocol(file, 'Обещание помощника на встрече', today, (mention,)))
                            registry.dispatch(file, today)
                            self._sync_notices(db)
                            message = self.style_profile().reminder(person.name.split()[0], title)
                            queue_mail(db, f'meeting-promise:{key}', 'meeting_promise', (f'{person.id}@company.example',),
                                       f'Напоминание · {title}', message, self.clock())
                            answer = f'Напомню ответственному до {due:%d.%m.%Y}.'
                            notice, needs_decision = '', False
                    db.execute('INSERT INTO meeting_requests VALUES (?, ?, ?, ?, ?)',
                               (key, request, answer, notice, needs_decision))
            materialize(db, self.directory)
        return answer

    def _meeting_task(self, registry: Registry, selector: str, today: date) -> tuple[str, str, date | None] | None:
        key = normalize(selector)
        known = {task.id: (task.title, task.owner or '', task.deadline[0])
                 for task in registry.assignments(today) if task.active}
        for task in self.dataset_view().tasks():
            if task.active:
                known.setdefault(task.id, (task.title, task.owner, task.due))
        matches = [record for item, record in known.items() if key in (normalize(item), normalize(record[0]))]
        matches = tuple(dict.fromkeys(matches))
        return matches[0] if len(matches) == 1 else None

    def _meeting_reminder_allowed(self, triage: Triage, title: str, owner: Person) -> bool:
        role = triage.organization.role_of(owner, self.profile.id)
        email = Email('meeting-request', self.clock(), owner.name, f'{owner.id}@company.example',
                      role, '', title, '', '')
        return not PROTECTED_MEETING_TASK.search(normalize(title)) and triage._needs_approval(email, role) is None

    def meeting_updates(self) -> tuple[tuple[str, str], ...]:
        with self.database() as db:
            return tuple((row['key'], row['notice']) for row in db.execute(
                'SELECT key, notice FROM meeting_requests WHERE needs_decision=1 ORDER BY rowid',
            ) if not self._telegram_sent(db, row['key']))

    def acknowledge_meeting_question(self, key: str) -> str:
        with self.database() as db, db:
            if not db.execute('UPDATE meeting_requests SET needs_decision=0 WHERE key=?', (key,)).rowcount:
                raise ValueError('Вопрос о встрече не найден.')
        return 'Вопрос отмечен как рассмотренный.'

    def _check_protocol(self, body: str) -> None:
        if not body.strip() or len(body) > 100_000:
            raise ValueError('Некорректный размер текста протокола.')
        followups(body, self.profile)

    @staticmethod
    def _draft(row: sqlite3.Row) -> Draft:
        return Draft(row['id'], row['body'], row['revision'], row['status'],
                     row['source'].startswith(ABSENT_SOURCE))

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
            inserted = db.execute(
                'INSERT OR IGNORE INTO protocol_telegram_deliveries '
                'SELECT id, ? FROM drafts WHERE id=?', (self.clock().astimezone(UTC).isoformat(), item),
            ).rowcount
            if inserted:
                self._event(db, 'protocol_telegram_delivered', str(item))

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
            self._event(db, 'correction', 'Сохранена правка протокола')
        messages = []
        for _, before, after in rules:
            messages.append(f'«{before}» → «{after}»' if after else f'удалять строку «{before}»')
        return Draft(item, body, revision + 1, 'draft', row['source'].startswith(ABSENT_SOURCE)), '\n'.join(messages)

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

    def _validate_protocol_events(self, db, body: str) -> None:
        checked = []
        for start, end, title in followups(body, self.profile):
            self.validate_meeting_slot(db, start, end, extra=checked)
            checked.append(Event(title, start, end))

    def approve_protocol(self, item: int, revision: int, *, deliver_calendar: bool = True) -> str:
        with self.database() as db, Registry(db, self.profile, HashEmbeddings()) as registry:
            with db:
                db.execute('BEGIN IMMEDIATE')
                row = self._draft_row(db, item, revision)
                already_approved = row['status'] == 'approved'
                if row['source'].startswith(ABSENT_SOURCE):
                    if not already_approved:
                        db.execute("UPDATE drafts SET status='approved', approved_day=? WHERE id=?",
                                   (self.today().isoformat(), item))
                    return 'Протокол утверждён. Для отправки поручений нажмите «⚡ Раздать в Телеграм + в календарь»: всё уйдёт исполнителям и встанет в календарь.'
                events = followups(row['body'], self.profile)
                if not already_approved:
                    self._validate_protocol_events(db, row['body'])
                    approved_day = date.fromisoformat(row['approved_day']) if row['approved_day'] else self.today()
                    file = f'telegram/protocol-{item}.txt'
                    day = date.fromisoformat(row['meeting_day'])
                    protocol = parse_protocol(row['body'], file, meeting_day=day)
                    wrapup = row['source'].startswith(WRAPUP_SOURCE_PREFIX)
                    render = None
                    if wrapup:
                        style = self.style_profile()
                        response_due = response_deadline(datetime.fromisoformat(row['ready_at']),
                                                         self.profile.timezone, approved_day)

                        def render(title: str, owner: str, deadline: str) -> str:
                            text = style.draft_assignment(title, name=owner.split()[0], due=deadline)
                            return f'{text} Жду ответ до {response_due:%d.%m.%Y, %H:%M}.'

                    ids = registry.approve(protocol)
                    registry.dispatch(file, approved_day, render=render)
                    recipients = tuple(json.loads(row['recipients']))
                    if recipients:
                        queue_mail(db, f'protocol:{item}', 'protocol', recipients,
                                   f'Протокол · {protocol.title}', row['body'], self.clock())
                    invite = bool(events) and deliver_calendar and self.demo_invites_enabled()
                    for index, (start, end, title) in enumerate(events):
                        queue_event(db, f'protocol:{item}:event:{index}', title, start, end,
                                    self.clock(), 'followup', recipients, invite=invite)
                    self._sync_notices(db)
                    if wrapup:
                        titles = {assignment.id: assignment.title for assignment in registry.assignments()}
                        tracker = self._followup(db, style=style)
                        org = self.organization()
                        for notice_id, task_id, owner in db.execute(
                            "SELECT rowid, task_id, recipient FROM assignment_outbox "
                            "WHERE profile_id=? AND event_key=? AND kind='assignment'", (self.profile.id, file),
                        ):
                            address = self._address(owner, org)
                            if address is not None:
                                assignee = org.resolve(address.partition('@')[0])
                                tracker.start(f'notice:{notice_id}', titles[task_id], assignee.id if assignee else address,
                                              owner.split()[0], due=response_due)
                    db.execute("UPDATE drafts SET status='approved', approved_day=? WHERE id=?",
                               (approved_day.isoformat(), item))
                    count = db.execute(
                        'SELECT count(*) FROM assignment_outbox WHERE profile_id=? AND event_key=? '
                        "AND kind IN ('assignment', 'assign_owner')", (self.profile.id, file),
                    ).fetchone()[0]
                    self._event(db, 'assignments_dispatched',
                                f'Поручения в очереди на отправку · {count}. Встреч в календаре · {len(events)}')
            materialize(db, self.directory)
            self._save_recording_approval(row['source'], row['body'])
        if already_approved:
            return 'Протокол уже утверждён. Локальная рассылка готова.'
        calendar_status = f'Встречи в календаре · {len(events)}.'
        if events and deliver_calendar and self.settings.demo:
            try:
                from .demo_dayplan import send_invites
                send_invites({}, [(title, start, end) for start, end, title in events], group='protocol')
            except Exception as exc:  # noqa: BLE001
                LOG.warning('google calendar failed: %s', exc)
        if events and deliver_calendar:
            try:
                self.flush_calendar()
            except CalendarError:
                calendar_status = f'В очереди на запись в календарь · {len(events)}.'
        return (f'Протокол утверждён. Поручения в реестре · {len(ids)}. '
                f'{calendar_status} Outlook-очередь готова.')

    def remind(self, today: date | None = None) -> int:
        with self.registry() as registry:
            skip = MeetingAssignments(self).registry_tasks(registry.db)
            count = len(registry.remind(today or self.today(), skip=skip))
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

    def metrics(self, today: date | None = None, *, since: date | None = None) -> dict:
        today = today or self.demo_day or self.today()
        start = since or today - timedelta(days=today.weekday())
        with self.registry() as registry:
            tasks = closure_stats(registry.assignments(today))
        snapshot = self.dataset_view().tasks()
        attention = set(owned_open(snapshot, self.profile.name)) | set(overdue_by_date(snapshot, today))
        with self.database() as db:
            dates = (start.isoformat(), today.isoformat())
            mail = db.execute(
                """WITH state AS (
                       SELECT CASE
                           WHEN resolution IS NULL AND json_extract(decision, '$.action') = ? THEN 'pending'
                           WHEN review.item IS NOT NULL THEN 'decided'
                           WHEN resolution IS NULL OR resolution IN ('autonomous', 'matrix_routine', 'matrix_digest')
                               THEN 'autonomous'
                           ELSE 'decided'
                       END AS status
                       FROM mail_items LEFT JOIN mail_leader_reviews AS review ON review.item = mail_items.id
                       WHERE received_day BETWEEN ? AND ?
                   )
                   SELECT count(*) AS total,
                          count(*) FILTER (WHERE status = 'autonomous') AS autonomous,
                          count(*) FILTER (WHERE status = 'pending') AS pending,
                          count(*) FILTER (WHERE status = 'decided') AS decided
                   FROM state""", (Action.ASK, *dates),
            ).fetchone()
            deliveries = [
                (datetime.fromisoformat(row['delivered_at']) - datetime.fromisoformat(row['ended_at'])).total_seconds()
                for row in db.execute(
                    'SELECT ended_at, delivered_at FROM drafts JOIN protocol_telegram_deliveries ON draft_id=id'
                ) if start <= datetime.fromisoformat(row['delivered_at']).astimezone(self.profile.timezone).date()
                <= today and row['delivered_at'] >= row['ended_at']
            ]
            plans = db.execute('SELECT count(*) FROM morning_deliveries WHERE day BETWEEN ? AND ?', dates).fetchone()[0]
            reminders = sum(start <= datetime.fromisoformat(row['created']).astimezone(self.profile.timezone).date()
                            <= today for row in db.execute(
                "SELECT created FROM artifacts WHERE kind IN "
                "('assignment_reminder', 'due_soon', 'followup_reminder', 'meeting_promise', 'meeting_reminder')"
            ))
            costs, calls, unpriced, incoming, outgoing, total_tokens = model_usage_report(
                self.directory / 'model-usage.sqlite3', start, today
            )
            protocols = db.execute(
                'SELECT ended_at, ready_at FROM drafts WHERE meeting_day BETWEEN ? AND ?',
                (start.isoformat(), today.isoformat()),
            ).fetchall()
            seconds = sum((datetime.fromisoformat(row['ready_at']) - datetime.fromisoformat(row['ended_at'])).total_seconds()
                          for row in protocols)
            assumption = self.profile.time_assumptions
            minutes_by_kind = {
                'mail': mail['autonomous'] * assumption.minutes_per_email,
                'protocol': len(protocols) * assumption.minutes_per_protocol,
                'plan': plans * assumption.minutes_per_plan,
                'meeting': assumption.delegated_meetings_per_week * assumption.minutes_per_meeting,
            }
            minutes = sum(minutes_by_kind.values())
            return {
                'week_start': start, 'through': today,
                'hours': round(minutes / 60, 2), 'minutes_by_kind': minutes_by_kind,
                'minutes_counts': {'mail': mail['autonomous'], 'protocol': len(protocols), 'plan': plans,
                                   'meeting': assumption.delegated_meetings_per_week},
                'reminders': reminders,
                'telegram_median': round(median(deliveries), 1) if deliveries else None,
                'telegram_protocols': len(deliveries), 'costs': costs, 'model_calls': calls,
                'model_unpriced': unpriced, 'input_tokens': incoming, 'output_tokens': outgoing, 'total_tokens': total_tokens,
                'assumptions': assumption, 'mail_total': mail['total'], 'mail_autonomous': mail['autonomous'],
                'mail_pending': mail['pending'], 'mail_decided': mail['decided'],
                'mail_percent': round(100 * mail['autonomous'] / mail['total'], 1) if mail['total'] else None,
                'protocols': len(protocols), 'protocol_seconds': round(seconds / len(protocols), 1) if protocols else None,
                'tasks': tasks, 'open_before': sum(task.active for task in snapshot), 'open_after': len(attention),
                'corrections': Corrections(db).learned_count(self.profile.id),
            }

    def events(self) -> list[sqlite3.Row]:
        with self.database() as db:
            return db.execute('SELECT id, created, kind, detail FROM events ORDER BY id DESC LIMIT 30').fetchall()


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
    stage.add_argument('--recipient', action='append', default=[])
    stage.add_argument('--leader-absent', action='store_true')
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
                                               args.ended_at, tuple(args.recipient), leader_absent=args.leader_absent)
                print(f'Протокол #{draft.id} · {draft.status}')
            case 'close':
                with service.registry() as registry:
                    registry.close(args.task_id, service.today())
                print('Поручение закрыто.')
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
