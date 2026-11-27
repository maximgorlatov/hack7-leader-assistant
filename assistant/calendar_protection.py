from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .models import normalize
from .morning import Event
from .profile import Profile

STRATEGY = 'стратегия'
ONE_ON_ONE = 'один_на_один'


class SlotConflict(ValueError):
    pass


@dataclass(frozen=True)
class CalendarBlock:
    title: str
    start: datetime
    end: datetime
    category: str
    employee: str = ''


def overlaps(start: datetime, end: datetime, events) -> bool:
    return any(start < event.end and event.start < end for event in events)


def fixed_blocks(profile: Profile, first: date, last: date) -> tuple[CalendarBlock, ...]:
    blocks = []
    day = first
    while day <= last:
        for slot in profile.protected_slots:
            if day.weekday() in slot.weekdays:
                blocks.append(CalendarBlock(
                    slot.title, datetime.combine(day, slot.start, profile.timezone),
                    datetime.combine(day, slot.end, profile.timezone), STRATEGY,
                ))
        day += timedelta(days=1)
    return tuple(blocks)


def first_free(profile: Profile, earliest: datetime, duration: timedelta, events,
               *, last_day: date) -> datetime | None:
    window = profile.calendar_protection
    day = earliest.date()
    while day <= last_day:
        if day.weekday() < 5:
            start = datetime.combine(day, window.work_start, profile.timezone)
            end = datetime.combine(day, window.work_end, profile.timezone)
            while start + duration <= end:
                if start >= earliest and not overlaps(start, start + duration, events):
                    return start
                start += timedelta(minutes=15)
        day += timedelta(days=1)
    return None


def protected_kind(event: Event) -> str:
    title = normalize(event.title)
    if ONE_ON_ONE in event.categories or title.startswith(('1:1 ', '1-на-1 ', 'один на один ')):
        return ONE_ON_ONE
    if STRATEGY in event.categories or title.startswith('стратегия'):
        return STRATEGY
    return ''


def employee_of(event: Event) -> str:
    title = event.title.strip()
    for prefix in ('1:1 с ', '1:1 ', 'один на один с ', 'один на один ', '1-на-1 с ', '1-на-1 '):
        if normalize(title).startswith(prefix):
            return title[len(prefix):].strip()
    return next(iter(event.attendees), '')


def week_bounds(day: date) -> tuple[date, date]:
    start = day - timedelta(days=day.weekday())
    return start, start + timedelta(days=6)


def propose(profile: Profile, now: datetime, week: date, events: tuple[Event, ...],
            employees: tuple[tuple[str, str], ...]) -> tuple[CalendarBlock, ...]:
    config = profile.calendar_protection
    start, last = week_bounds(week)
    lower = datetime.combine(start, time.min, profile.timezone)
    upper = datetime.combine(last + timedelta(days=1), time.min, profile.timezone)
    earliest = max(lower, now)
    if earliest >= upper:
        return ()
    blocks = []
    fixed = fixed_blocks(profile, start, last)

    def remaining(category: str, quota: int, *, name: str = '', selector: str = '') -> int:
        booked = sum(
            int((min(event.end, upper) - max(event.start, lower)).total_seconds() // 60)
            for event in events if protected_kind(event) == category and event.start < upper and event.end > lower
            and (not name or {normalize(employee_of(event)), *(normalize(a) for a in event.attendees)}
                 & {normalize(name), normalize(selector)})
        )
        return max(0, quota - booked)

    def allocate(title, category, minutes, *, employee=''):
        while minutes > 0:
            size = min(minutes, 60 if category == STRATEGY else 30)
            duration = timedelta(minutes=size)
            booked = (*events, *blocks)
            slot = next((block.start for block in fixed if category == STRATEGY and block.start >= earliest
                         and block.end - block.start >= duration
                         and not overlaps(block.start, block.start + duration, booked)), None)
            if slot is None:
                slot = first_free(profile, earliest, duration, (*booked, *fixed), last_day=last)
            if slot is None:
                return
            blocks.append(CalendarBlock(title, slot, slot + duration, category, employee))
            minutes -= size

    strategy_minutes = config.strategy_minutes or sum(
        int((block.end - block.start).total_seconds() // 60) for block in fixed
    )
    allocate('Стратегия', STRATEGY, remaining(STRATEGY, strategy_minutes))
    if employees:
        quota, remainder = divmod(config.one_on_one_minutes, len(employees))
        for index, (selector, name) in enumerate(employees):
            minutes = remaining(ONE_ON_ONE, quota + (index < remainder), name=name, selector=selector)
            allocate(f'1:1 с {name}', ONE_ON_ONE, minutes, employee=selector)
    return tuple(sorted(blocks, key=lambda block: block.start))
