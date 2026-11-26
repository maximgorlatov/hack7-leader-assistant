from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo

from .style import StyleProfile

DEFAULT_ESCALATION_DELAY = timedelta(hours=2)


def _instant(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('Для контроля срока нужно время с часовым поясом.')
    return value.astimezone(UTC).isoformat(timespec='microseconds')


def response_deadline(now: datetime, timezone: tzinfo, due: datetime | date | None = None) -> datetime:
    _instant(now)
    if isinstance(due, datetime):
        _instant(due)
        return due
    return datetime.combine(due or now.astimezone(timezone).date(), time(18), timezone)


@dataclass(frozen=True)
class FollowupNotice:
    id: int
    task_id: str
    kind: str
    recipient: str
    text: str


class Followup:
    """Track response deadlines and persist transport-neutral notifications."""

    def __init__(self, db: sqlite3.Connection, profile_id: str, timezone: tzinfo, *,
                 clock: Callable[[], datetime], style: StyleProfile | None = None,
                 escalation_delay: timedelta = DEFAULT_ESCALATION_DELAY) -> None:
        if escalation_delay <= timedelta(0):
            raise ValueError('Интервал до эскалации должен быть положительным.')
        self.db, self.profile_id, self.timezone = db, profile_id, timezone
        self.clock, self.style, self.escalation_delay = clock, style or StyleProfile(), escalation_delay
        db.execute("""
            CREATE TABLE IF NOT EXISTS followup_tasks (
                profile_id TEXT NOT NULL, task_id TEXT NOT NULL, title TEXT NOT NULL,
                assignee TEXT NOT NULL, name TEXT NOT NULL, due TEXT NOT NULL,
                escalate_at TEXT, escalated INTEGER NOT NULL DEFAULT 0,
                stopped INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (profile_id, task_id)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS followup_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT, profile_id TEXT NOT NULL, task_id TEXT NOT NULL,
                kind TEXT NOT NULL, event_key TEXT NOT NULL, recipient TEXT NOT NULL, text TEXT NOT NULL,
                sent INTEGER NOT NULL DEFAULT 0, UNIQUE (profile_id, task_id, kind, event_key)
            )
        """)

    def start(self, task_id: str, title: str, assignee: str, name: str, *,
              due: datetime | date | None = None) -> datetime:
        if not all(value.strip() for value in (task_id, title, assignee, name)):
            raise ValueError('Укажите ID, текст и исполнителя поручения.')
        deadline = response_deadline(self.clock(), self.timezone, due)
        self.db.execute(
            'INSERT OR IGNORE INTO followup_tasks (profile_id, task_id, title, assignee, name, due) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (self.profile_id, task_id, title, assignee, name, _instant(deadline)),
        )
        row = self.db.execute(
            'SELECT title, assignee, due FROM followup_tasks WHERE profile_id=? AND task_id=?',
            (self.profile_id, task_id),
        ).fetchone()
        if (row[0], row[1]) != (title, assignee):
            raise ValueError('Этот ID контроля уже связан с другим поручением или исполнителем.')
        return datetime.fromisoformat(row[2]).astimezone(self.timezone)

    def _queue(self, task_id: str, kind: str, recipient: str, text: str, key: str = '') -> None:
        self.db.execute(
            'INSERT OR IGNORE INTO followup_outbox (profile_id, task_id, kind, event_key, recipient, text) '
            'VALUES (?, ?, ?, ?, ?, ?)', (self.profile_id, task_id, kind, key, recipient, text),
        )

    def tick(self) -> None:
        now = self.clock()
        instant = _instant(now)
        for task_id, title, assignee, name, escalate_at in self.db.execute(
            'SELECT task_id, title, assignee, name, escalate_at FROM followup_tasks AS task '
            'WHERE profile_id=? AND stopped=0 AND escalated=0 AND COALESCE(escalate_at, due)<=? '
            'AND (escalate_at IS NOT NULL OR NOT EXISTS (SELECT 1 FROM followup_outbox AS notice '
            "WHERE notice.profile_id=task.profile_id AND notice.task_id=task.task_id AND notice.kind='reminder')) "
            'ORDER BY COALESCE(escalate_at, due), task_id', (self.profile_id, instant),
        ).fetchall():
            if escalate_at is None:
                self._queue(task_id, 'reminder', assignee, self.style.reminder(name, title))
            else:
                self._queue(task_id, 'escalation', self.profile_id,
                            f'По поручению «{title}» ответа нет. Исполнитель — {name}. '
                            'Напоминание отправлено. Решите, связаться с исполнителем или сменить срок.')
                self.db.execute('UPDATE followup_tasks SET escalated=1 WHERE profile_id=? AND task_id=?',
                                (self.profile_id, task_id))

    def stop(self, task_id: str) -> None:
        self.db.execute('UPDATE followup_tasks SET stopped=1 WHERE profile_id=? AND task_id=?',
                        (self.profile_id, task_id))
        self.db.execute(
            "DELETE FROM followup_outbox WHERE profile_id=? AND task_id=? AND kind IN ('reminder', 'escalation') "
            'AND sent=0', (self.profile_id, task_id),
        )

    def receive(self, task_id: str, assignee: str, reply_id: str, text: str, *,
                summary: str | None = None, next_step: str | None = None) -> None:
        compact = ' '.join(text.split())
        if not reply_id.strip() or not compact:
            raise ValueError('Укажите ID и текст ответа.')
        row = self.db.execute(
            'SELECT title, name, assignee FROM followup_tasks WHERE profile_id=? AND task_id=?',
            (self.profile_id, task_id),
        ).fetchone()
        if row is None or row[2] != assignee:
            raise ValueError('Ответ должен быть связан с поручением этого исполнителя.')
        title, name = row[0], row[1]
        summary = ' '.join((summary or '').split()) or (compact if len(compact) <= 240 else compact[:239] + '…')
        step = (next_step or '').strip() or 'Проверьте результат и подтвердите закрытие или уточните срок.'
        self.stop(task_id)
        self._queue(task_id, 'reply', self.profile_id,
                    f'«{title}». Ответ от {name}: {summary}\nСледующий шаг — {step}', reply_id)

    def pending(self) -> tuple[FollowupNotice, ...]:
        rows = self.db.execute(
            'SELECT id, task_id, kind, recipient, text FROM followup_outbox '
            'WHERE profile_id=? AND sent=0 ORDER BY id', (self.profile_id,),
        )
        return tuple(FollowupNotice(*row) for row in rows)

    def acknowledge(self, notice_id: int) -> None:
        notice = self.db.execute(
            'SELECT task_id, kind FROM followup_outbox WHERE profile_id=? AND id=? AND sent=0',
            (self.profile_id, notice_id),
        ).fetchone()
        if notice and notice[1] == 'reminder':
            escalate_at = _instant(self.clock().astimezone(UTC) + self.escalation_delay)
            self.db.execute('UPDATE followup_tasks SET escalate_at=? WHERE profile_id=? AND task_id=? AND stopped=0',
                            (escalate_at, self.profile_id, notice[0]))
        self.db.execute('UPDATE followup_outbox SET sent=1 WHERE profile_id=? AND id=?',
                        (self.profile_id, notice_id))
