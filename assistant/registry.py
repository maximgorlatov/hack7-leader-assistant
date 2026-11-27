from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Collection
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

from .assignment_matching import match_candidates, unambiguous
from .embeddings import Embeddings
from .memory import Source
from .profile import Profile
from .protocols import Mention, Protocol, known_owner, parse_protocol

WRAPUP_SOURCE_PREFIX = 'meeting-wrapup:'
TASK_UPDATE_PREFIX = 'telegram/task-update/'

_SCHEMA = """
CREATE TABLE IF NOT EXISTS assignment_protocols (
    profile_id TEXT NOT NULL, file TEXT NOT NULL, fingerprint TEXT NOT NULL,
    PRIMARY KEY (profile_id, file)
);
CREATE TABLE IF NOT EXISTS assignment_mentions (
    profile_id TEXT NOT NULL, file TEXT NOT NULL, locator TEXT NOT NULL,
    task_id TEXT NOT NULL, meeting_day TEXT, payload TEXT NOT NULL,
    PRIMARY KEY (profile_id, file, locator)
);
CREATE TABLE IF NOT EXISTS assignment_closures (
    profile_id TEXT NOT NULL, task_id TEXT NOT NULL, closed_on TEXT NOT NULL,
    PRIMARY KEY (profile_id, task_id, closed_on)
);
CREATE TABLE IF NOT EXISTS assignment_match_reviews (
    profile_id TEXT NOT NULL, file TEXT NOT NULL, locator TEXT NOT NULL,
    task_id TEXT NOT NULL, candidate_id TEXT NOT NULL, score REAL NOT NULL,
    candidate_file TEXT NOT NULL, candidate_locator TEXT NOT NULL,
    PRIMARY KEY (profile_id, file, locator, candidate_id)
);
CREATE TABLE IF NOT EXISTS assignment_outbox (
    profile_id TEXT NOT NULL, kind TEXT NOT NULL, task_id TEXT NOT NULL,
    recipient TEXT NOT NULL, event_key TEXT NOT NULL, queued_on TEXT NOT NULL, message TEXT NOT NULL,
    PRIMARY KEY (profile_id, kind, task_id, recipient, event_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS assignment_one_dispatch
    ON assignment_outbox (profile_id, task_id, event_key)
    WHERE kind IN ('assignment', 'assign_owner');
"""


def _decode(payload: str) -> Mention:
    item = json.loads(payload)
    item['source'] = Source(**item['source'])
    item['due'] = date.fromisoformat(item['due']) if item['due'] else None
    return Mention(**item)


@dataclass(frozen=True)
class Assignment:
    id: str
    mentions: tuple[Mention, ...]
    closed_on: date | None

    @property
    def title(self) -> str:
        return self.mentions[0].title

    @property
    def owner(self) -> str | None:
        return next((mention.owner for mention in reversed(self.mentions) if mention.owner), None)

    @property
    def deadline(self) -> tuple[date | None, str | None]:
        return next(((mention.due, mention.due_note) for mention in reversed(self.mentions)
                     if mention.due or mention.due_note), (None, None))

    @property
    def meeting_count(self) -> int:
        return len({mention.source.file for mention in self.mentions
                    if not mention.source.file.startswith(TASK_UPDATE_PREFIX)})

    @property
    def active(self) -> bool:
        return self.closed_on is None and not self.mentions[-1].completed

    def overdue(self, today: date) -> bool:
        due, _ = self.deadline
        return self.active and due is not None and due < today


@dataclass(frozen=True)
class Notice:
    kind: str
    task_id: str
    recipient: str
    message: str


@dataclass(frozen=True)
class MatchReview:
    task_id: str
    candidate_id: str
    file: str
    locator: str
    score: float
    candidate_file: str
    candidate_locator: str


@dataclass(frozen=True)
class PendingAssignment:
    draft_id: int
    revision: int
    mention: Mention


class Registry:
    def __init__(self, database: str | Path | sqlite3.Connection, profile: Profile, embeddings: Embeddings) -> None:
        if isinstance(database, sqlite3.Connection) and database.in_transaction:
            raise ValueError('Откройте реестр до начала транзакции.')
        self._owns_db = not isinstance(database, sqlite3.Connection)
        self.db = sqlite3.connect(database) if self._owns_db else database
        self.db.executescript(_SCHEMA)
        self.profile = profile
        self.embeddings = embeddings

    def __enter__(self) -> Registry:
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        if self._owns_db:
            self.db.close()

    @contextmanager
    def _write(self):
        if self.db.in_transaction:
            yield
        else:
            with self.db:
                self.db.execute('BEGIN IMMEDIATE')
                yield

    def _mentions(self, as_of: date | None = None) -> list[tuple[str, Mention]]:
        cutoff = as_of.isoformat() if as_of else None
        rows = self.db.execute(
            'SELECT task_id, payload FROM assignment_mentions WHERE profile_id=? '
            'AND (? IS NULL OR meeting_day IS NULL OR meeting_day<=?) '
            "ORDER BY meeting_day IS NULL, meeting_day, file LIKE 'telegram/task-update/%', "
            'file, CAST(substr(locator, 2) AS INTEGER)',
            (self.profile.id, cutoff, cutoff),
        )
        return [(task_id, _decode(payload)) for task_id, payload in rows]

    def assignments(self, as_of: date | None = None) -> tuple[Assignment, ...]:
        grouped: dict[str, list[Mention]] = {}
        for task_id, mention in self._mentions(as_of):
            grouped.setdefault(task_id, []).append(mention)
        cutoff = as_of.isoformat() if as_of else None
        closures = dict(self.db.execute(
            'SELECT task_id, MAX(closed_on) FROM assignment_closures WHERE profile_id=? '
            'AND (? IS NULL OR closed_on<=?) GROUP BY task_id', (self.profile.id, cutoff, cutoff),
        ))
        results = []
        for task_id, mentions in grouped.items():
            latest = mentions[-1]
            closed = date.fromisoformat(closures[task_id]) if task_id in closures else None
            if latest.day is not None and (closed is None or latest.day > closed):
                closed = latest.day if latest.completed else None
            results.append(Assignment(task_id, tuple(mentions), closed))
        return tuple(results)

    def pending(self) -> tuple[PendingAssignment, ...]:
        """Read staged wrapups from the same draft that is edited and approved."""
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='drafts'").fetchone() is None:
            return ()
        rows = self.db.execute(
            "SELECT id, revision, body, meeting_day FROM drafts WHERE source LIKE ? AND status!='approved' ORDER BY id",
            (f'{WRAPUP_SOURCE_PREFIX}%',),
        )
        return tuple(
            PendingAssignment(item, revision, mention)
            for item, revision, body, day in rows
            for mention in parse_protocol(body, f'telegram/protocol-{item}.txt',
                                         meeting_day=date.fromisoformat(day)).mentions
        )

    def approve(self, protocol: Protocol, *, links: dict[str, str] | None = None) -> tuple[str, ...]:
        """Atomically register the approved source. Its file identity is stable across retries."""
        links = links or {}
        encoded = json.dumps({'protocol': asdict(protocol), 'links': links}, ensure_ascii=False,
                             default=str, sort_keys=True)
        fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
        if links.keys() - {mention.source.locator for mention in protocol.mentions}:
            raise ValueError('Ручная связь указывает на отсутствующую строку протокола')
        profile_id = self.profile.id
        with self._write():
            existing = self.db.execute(
                'SELECT fingerprint FROM assignment_protocols WHERE profile_id=? AND file=?',
                (profile_id, protocol.file),
            ).fetchone()
            if existing:
                if existing[0] != fingerprint:
                    raise ValueError(f'Протокол уже утверждён в другой версии: {protocol.file}')
                return self._protocol_tasks(protocol.file)
            previous = self._mentions()
            existing_ids = {task_id for task_id, _ in previous}
            if set(links.values()) - existing_ids:
                raise ValueError('Ручная связь указывает на отсутствующее поручение этого профиля')
            self.db.execute('INSERT INTO assignment_protocols VALUES (?, ?, ?)',
                            (profile_id, protocol.file, fingerprint))
            for mention in protocol.mentions:
                locator = mention.source.locator
                task_id = links.get(locator)
                if task_id is None:
                    matches = match_candidates(self.embeddings, mention, previous)
                    task_id = unambiguous(matches)
                    if task_id is None:
                        key = f'{protocol.file}\0{locator}'.encode()
                        task_id = 'a-' + hashlib.sha256(key).hexdigest()[:16]
                        self.db.executemany(
                            'INSERT INTO assignment_match_reviews VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                            ((profile_id, protocol.file, locator, task_id, match.task_id, match.score,
                              match.prior.source.file, match.prior.source.locator)
                             for match in matches),
                        )
                payload = json.dumps(asdict(mention), default=str, ensure_ascii=False)
                self.db.execute('INSERT INTO assignment_mentions VALUES (?, ?, ?, ?, ?, ?)',
                                (profile_id, protocol.file, locator, task_id, mention.source.date, payload))
                previous.append((task_id, mention))
        return self._protocol_tasks(protocol.file)

    def _protocol_tasks(self, file: str) -> tuple[str, ...]:
        rows = self.db.execute(
            'SELECT task_id FROM assignment_mentions WHERE profile_id=? AND file=? '
            'ORDER BY CAST(substr(locator, 2) AS INTEGER)', (self.profile.id, file),
        )
        return tuple(dict.fromkeys(task_id for (task_id,) in rows))

    def reviews(self) -> tuple[MatchReview, ...]:
        return tuple(MatchReview(*row) for row in self.db.execute(
            'SELECT task_id, candidate_id, file, locator, score, candidate_file, candidate_locator '
            'FROM assignment_match_reviews '
            'WHERE profile_id=? ORDER BY file, locator, score DESC', (self.profile.id,),
        ))

    def close(self, task_id: str, on: date) -> None:
        with self._write():
            task = next((task for task in self.assignments(on) if task.id == task_id), None)
            if task is None:
                raise ValueError(f'Поручение {task_id} ещё не появилось на {on} в этом профиле')
            if task.active:
                self.db.execute(
                    'INSERT INTO assignment_closures VALUES (?, ?, ?) ON CONFLICT DO NOTHING',
                    (self.profile.id, task_id, on.isoformat()),
                )

    def revise(self, task: Assignment, today: date, owner: str, due: date) -> None:
        with self._write():
            file = f'{TASK_UPDATE_PREFIX}{task.id}'
            revision = self.db.execute(
                'SELECT count(*) FROM assignment_mentions WHERE profile_id=? AND file=?',
                (self.profile.id, file),
            ).fetchone()[0] + 1
            source = Source(file, 'Telegram', None, today.isoformat(), f'L{revision}', task.title)
            mention = Mention(task.title, owner, due, None, False, source)
            payload = json.dumps(asdict(mention), ensure_ascii=False, default=str)
            self.db.execute('INSERT INTO assignment_mentions VALUES (?, ?, ?, ?, ?, ?)',
                            (self.profile.id, file, source.locator, task.id, source.date, payload))

    def _queue(self, notice: Notice, key: str, today: date) -> bool:
        return bool(self.db.execute(
            'INSERT INTO assignment_outbox VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING',
            (self.profile.id, notice.kind, notice.task_id, notice.recipient, key, today.isoformat(), notice.message),
        ).rowcount)

    def outbox(self) -> tuple[Notice, ...]:
        return tuple(Notice(*row) for row in self.db.execute(
            'SELECT kind, task_id, recipient, message FROM assignment_outbox '
            'WHERE profile_id=? ORDER BY rowid', (self.profile.id,),
        ))

    def dispatch(self, file: str, today: date, *,
                 render: Callable[[str, str, str], str] | None = None) -> tuple[Notice, ...]:
        with self._write():
            approved = self.db.execute(
                'SELECT 1 FROM assignment_protocols WHERE profile_id=? AND file=?',
                (self.profile.id, file),
            ).fetchone()
            if not approved:
                raise ValueError('Сначала утвердите протокол')
            notices = []
            for task in self.assignments(today):
                if not task.active or not any(mention.source.file == file for mention in task.mentions):
                    continue
                due, note = task.deadline
                recipient = task.owner if known_owner(task.owner) else self.profile.name
                kind = 'assignment' if known_owner(task.owner) else 'assign_owner'
                lead = 'Поручение' if kind == 'assignment' else 'Уточните исполнителя'
                deadline = str(due or note or 'требуется уточнить')
                message = f'{lead} «{task.title}». Срок — {deadline}.'
                if render and kind == 'assignment':
                    message = render(task.title, recipient, deadline)
                notice = Notice(kind, task.id, recipient, message)
                if self._queue(notice, file, today):
                    notices.append(notice)
            return tuple(notices)

    def remind(self, today: date, *, skip: Collection[str] = ()) -> tuple[Notice, ...]:
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            notices = []
            for task in self.assignments(today):
                due, _ = task.deadline
                if not task.active or due is None or task.id in skip:
                    continue
                days = (due - today).days
                if days < 0:
                    notice = self.overdue_notice(task)
                elif days <= self.profile.reminder_days and known_owner(task.owner):
                    message = f'Проверьте исполнение «{task.title}». Срок — {due}.'
                    notice = Notice('due_soon', task.id, task.owner, message)
                else:
                    continue
                if self._queue(notice, due.isoformat(), today):
                    notices.append(notice)
            return tuple(notices)

    def overdue_notice(self, task: Assignment) -> Notice:
        due, _ = task.deadline
        message = f'Просрочено «{task.title}». Срок — {due}, исполнитель — {task.owner or "не указан"}.'
        return Notice('overdue', task.id, self.profile.name, message)
