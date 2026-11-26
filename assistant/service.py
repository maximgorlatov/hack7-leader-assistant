from __future__ import annotations

import argparse
import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from .authority import format_rub, record_expense
from .corrections import Corrections
from .delivery import ADDRESS, SCHEMA as ARTIFACTS, artifact_id, materialize, queue_event, queue_mail
from .embeddings import HashEmbeddings
from .metrics import closure_stats
from .models import Action, Email, Organization, Person, Proposal, normalize, read_inbox
from .morning import MorningPlan, build_plan, read_calendar
from .profile_store import Profiles
from .protocol_edit import apply_rules, followups, revised
from .protocols import parse_protocol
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


@dataclass(frozen=True)
class Draft:
    id: int
    body: str
    revision: int
    status: str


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

    def ingest(self, through: datetime | None = None, *, emails: list[Email] | None = None) -> int:
        cutoff = through or self.clock()
        inserted = 0
        with self.database() as db:
            known = {row[0] for row in db.execute('SELECT source_id FROM mail_items')}
            triage = self._triage(db, with_provider=True)
            pending = []
            for email in self.inbox() if emails is None else emails:
                received = email.received
                if received.tzinfo is None:
                    received = received.replace(tzinfo=self.profile.timezone)
                received = received.astimezone(self.profile.timezone)
                if email.id not in known and received <= cutoff:
                    pending.append((email, received.date(), triage.classify(email)))
            with db:
                db.execute('BEGIN IMMEDIATE')
                for email, received_day, decision in pending:
                    cursor = db.execute(
                        'INSERT OR IGNORE INTO mail_items (source_id, received_day, payload, decision, first_action) '
                        'VALUES (?, ?, ?, ?, ?)',
                        (email.id, received_day.isoformat(), _json(asdict(email)), _json(asdict(decision)), decision.action),
                    )
                    if cursor.rowcount:
                        self._queue_triage(db, f'mail:{cursor.lastrowid}', email, decision)
                        inserted += 1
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
            calendar = self.dataset / 'calendar.ics'
            snapshot = self.dataset / 'tasks.csv'
            extra = tuple(event for (key,) in db.execute("SELECT key FROM artifacts WHERE kind='followup'")
                          for event in read_calendar(self.directory / 'calendar' / f'{artifact_id(key)}.ics',
                                                     self.profile.timezone))
            plan = build_plan(today, self.profile, calendar if calendar.is_file() else None,
                              snapshot if snapshot.is_file() else None,
                              [(_email(row), _decision(row)) for row in rows], assignments=tasks, extra_events=extra)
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

    def _mail_row(self, db: sqlite3.Connection, item: int) -> sqlite3.Row:
        row = db.execute('SELECT * FROM mail_items WHERE id=?', (item,)).fetchone()
        if row is None or row['resolution'] or _decision(row).action != Action.ASK:
            raise ValueError('Решение уже принято или письмо недоступно.')
        return row

    def resolve_mail(self, item: int, outcome: str, route: str = '') -> str:
        with self.database() as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                email = _email(self._mail_row(db, item))
                key = f'manual-mail:{item}'
                if outcome == 'delegate':
                    assignee = self._triage(db).routes.get(route) or self.organization().resolve(route)
                    if assignee is None:
                        raise ValueError('Укажите существующий маршрут, ID или полное имя сотрудника.')
                    result = f'Делегировано · {assignee.name}'
                    self._queue_triage(db, key, email, Decision(Action.DELEGATE, result, 'leader', assignee))
                elif outcome in ('approve', 'reject'):
                    result = 'Запрос утверждён руководителем.' if outcome == 'approve' else 'Запрос отклонён руководителем.'
                    if ADDRESS.fullmatch(email.from_email):
                        queue_mail(db, key, 'mail_decision', (email.from_email,), email.subject, result, self.clock())
                else:
                    raise ValueError('Неизвестное решение.')
                db.execute('UPDATE mail_items SET resolution=? WHERE id=?', (outcome, item))
                self._event(db, 'mail_decision', f'{result} · {email.subject}')
            materialize(db, self.directory)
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
                guarded = triage.classify(email).source == 'mandatory'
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
                db.execute('UPDATE mail_items SET decision=? WHERE id=?', (_json(asdict(decision)), item))
                self._queue_triage(db, f'corrected-mail:{item}', email, decision)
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
