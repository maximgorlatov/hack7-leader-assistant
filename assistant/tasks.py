from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .models import normalize

DONE = frozenset({'готово', 'сделано', 'выполнено', 'выполнен', 'выполнена', 'завершена',
                  'закрыта', 'закрыто', 'отменена', 'отменено', 'done', 'completed', 'cancelled'})


@dataclass(frozen=True)
class TaskRecord:
    id: str
    title: str
    owner: str
    due: date | None
    status: str
    origin: str

    @property
    def active(self) -> bool:
        return normalize(self.status) not in DONE

    def overdue(self, today: date) -> bool:
        return self.overdue_by_date(today) or (
            self.active and normalize(self.status) in {'просрочена', 'просрочено'}
        )

    def overdue_by_date(self, today: date) -> bool:
        return self.active and self.due is not None and self.due < today


def read_tasks(path: str | Path) -> tuple[TaskRecord, ...]:
    with Path(path).open(encoding='utf-8-sig', newline='') as handle:
        reader = csv.DictReader(handle)
        return tuple(TaskRecord(row.get('id') or f'L{reader.line_num}', row['task'], row['owner'],
                                date.fromisoformat(row['due']) if row['due'].strip() else None,
                                row['status'], row.get('source') or '')
                     for row in reader)


def owned_open(tasks: tuple[TaskRecord, ...], owner: str) -> tuple[TaskRecord, ...]:
    key = normalize(owner)
    return tuple(task for task in tasks if task.active and normalize(task.owner) == key)


def overdue_by_date(tasks: tuple[TaskRecord, ...], today: date) -> tuple[TaskRecord, ...]:
    return tuple(task for task in tasks if task.overdue_by_date(today))
