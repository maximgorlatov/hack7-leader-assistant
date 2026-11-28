"""Rebase dated demo inputs without rewriting the source files."""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .models import Email, read_inbox
from .morning import MONTHS, WEEKDAYS, Event, day_label, read_calendar
from .tasks import TaskRecord, read_tasks

# The second day of the supplied snapshot is the demo's current day.
SNAPSHOT_DAY = date(2026, 12, 8)
CUSTOMER_DEMO_DAY = date(2026, 11, 27)
SNAPSHOT_CALENDAR_ID = 'PRODID:-//Kuznitsa//Synthetic//RU'
PUBLIC_DEMO_DAY = date(2026, 1, 14)
PUBLIC_DEMO_CALENDAR_ID = 'PRODID:-//Kuznitsa//Public Demo//RU'
ARCHITECTURE_MEETING = 'demo-architecture'
FOLLOWUP_MEETING = 'demo-followup'
RECURRING_TASK = 'Сверить прогноз продаж SMB'
NEW_TASK = 'Подготовить сводку по требованиям'
ORIGINAL_PHRASE = 'дорожную карту'
MONTH_NAMES = ('январь', 'февраль', 'март', 'апрель', 'май', 'июнь',
               'июль', 'август', 'сентябрь', 'октябрь', 'ноябрь', 'декабрь')


def demo_summary(dataset: Path) -> tuple[str, str]:
    sources = (dataset.parent / 'protocols').rglob('07-14*Summary.txt')
    source = next(sources, None)
    if source is not None:
        lines = source.read_text(encoding='utf-8-sig').splitlines()
        excerpt = next((line for line in lines if ORIGINAL_PHRASE in line), None)
        if excerpt:
            return 'Архитектура проекта · фрагмент протокола заказчика', excerpt
    return 'Архитектура проекта · сценарий', f'- Команда подготовит {ORIGINAL_PHRASE} на следующую встречу.'


def demo_protocols(dataset: Path, day: date) -> dict[str, str]:
    title, excerpt = demo_summary(dataset)
    tomorrow = day + timedelta(days=1)
    return {
        ARCHITECTURE_MEETING: (
            f'{title}\n\n## Обсудили\n{excerpt}\n\n## Поручения\n'
            f'- [ ] Алексей Новиков: {RECURRING_TASK}; срок: {tomorrow}\n'
            f'- [ ] Анна Волкова: {NEW_TASK}; срок: {day}\n\n'
            f'Встреча: {tomorrow}T11:00 | {tomorrow}T11:30 | Сверка архитектуры'
        ),
        FOLLOWUP_MEETING: f'Сверка формулировок\n{excerpt}',
    }


class DemoData:
    def __init__(self, dataset: Path, today: date) -> None:
        self.dataset, self.today = dataset, today
        header = []
        try:
            with (dataset / 'calendar.ics').open(encoding='utf-8-sig') as calendar:
                header = [calendar.readline().strip() for _ in range(4)]
        except (OSError, UnicodeError):
            pass
        self.is_snapshot = SNAPSHOT_CALENDAR_ID in header
        self.is_synthetic = PUBLIC_DEMO_CALENDAR_ID in header
        source_day = today
        if self.is_snapshot:
            source_day = SNAPSHOT_DAY
        elif self.is_synthetic:
            source_day = PUBLIC_DEMO_DAY
        self.offset = today - source_day

    def inbox(self) -> list[Email]:
        path = self.dataset / 'inbox.csv'
        emails = read_inbox(path) if path.is_file() else []
        if not self.offset:
            return emails
        return [replace(email, received=email.received + self.offset, subject=self.text(email.subject),
                        body=self.text(email.body)) for email in emails]

    def calendar(self, zone: ZoneInfo) -> tuple[Event, ...]:
        path = self.dataset / 'calendar.ics'
        events = read_calendar(path, zone) if path.is_file() else ()
        return tuple(replace(event, start=event.start + self.offset, end=event.end + self.offset)
                     for event in events) if self.offset else events

    def tasks(self) -> tuple[TaskRecord, ...]:
        path = self.dataset / 'tasks.csv'
        tasks = read_tasks(path) if path.is_file() else ()
        return tuple(replace(task, title=self.text(task.title), due=task.due + self.offset if task.due else None)
                     for task in tasks) if self.offset else tasks

    def text(self, text: str) -> str:
        if not self.is_snapshot or not self.offset:
            return text

        def shifted(day: int) -> date:
            return SNAPSHOT_DAY.replace(day=day) + self.offset

        yesterday, tomorrow = (self.today + timedelta(days=days) for days in (-1, 1))
        first, last = (day_label(shifted(day), full=True) for day in (20, 30))
        vacation = f'{shifted(20).day}–{last}' if shifted(20).month == shifted(30).month else f'{first} — {last}'
        replacements = (
            ('20–30 декабря', vacation),
            ('25 декабря', day_label(shifted(25), full=True)),
            ('18 февраля', day_label(date(SNAPSHOT_DAY.year + 1, 2, 18) + self.offset, full=True)),
            ('12.12', shifted(12).strftime('%d.%m')),
            ('15.12', shifted(15).strftime('%d.%m')),
            ('с понедельника на среду', f'с {day_label(yesterday, full=True)} на {day_label(tomorrow, full=True)}'),
            ('на среду', f'на {WEEKDAYS[tomorrow.weekday()]}'),
            ('за декабрь', f'за {MONTH_NAMES[self.today.month - 1]}'),
            ('за ноябрь', f'за {MONTH_NAMES[(self.today.month - 2) % 12]}'),
            ('декабря', MONTHS[self.today.month - 1]),
            ('января', MONTHS[self.today.month % 12]),
        )
        # Replace in one pass so a new date or month cannot be shifted twice.
        values = dict(replacements)
        return re.sub('|'.join(re.escape(source) for source in values), lambda match: values[match[0]], text)
