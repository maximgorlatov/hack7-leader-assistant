from __future__ import annotations

import argparse
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

from .corrections import Corrections
from .embeddings import HashEmbeddings
from .mail_groups import copies_label, mail_key
from .models import DATASET, DEFAULT_PROFILE, Action, Email, Organization, category_key, read_inbox
from .profile import Profile, load_profile
from .proactive import Commitment, MeetingReminder, commitments, meeting_reminders
from .protocols import Protocol, read_protocols
from .registry import Assignment, Registry
from .tasks import TaskRecord, overdue_by_date, owned_open, read_tasks
from .triage import Decision, Triage, add_mode_arguments, mode_and_provider


@dataclass(frozen=True)
class Event:
    title: str
    start: datetime
    end: datetime
    categories: tuple[str, ...] = ()
    all_day: bool = False
    attendees: tuple[str, ...] = ()


@dataclass(frozen=True)
class Task:
    title: str
    owner: str
    due: date


@dataclass(frozen=True)
class MorningPlan:
    today: date
    leader: str
    meetings: tuple[Event, ...]
    protected: tuple[Event, ...]
    conflicts: tuple[tuple[Event, Event], ...]
    approvals: tuple[tuple[Email, Decision], ...]
    overdue: tuple[Task, ...]
    recurring: tuple[Assignment, ...] = ()
    leader_tasks: tuple[TaskRecord, ...] = ()
    approval_counts: dict[str, int] = field(default_factory=dict)
    commitments: tuple[Commitment, ...] = ()
    meeting_reminders: tuple[MeetingReminder, ...] = ()


def _ics_text(value: str) -> str:
    return re.sub(r'\\([nN,;\\])', lambda match: '\n' if match[1].lower() == 'n' else match[1], value)


def _ics_datetime(key: str, value: str, timezone: ZoneInfo) -> tuple[datetime, bool]:
    if 'VALUE=DATE' in key.split(';')[1:] or re.fullmatch(r'\d{8}', value):
        return datetime.strptime(value, '%Y%m%d').replace(tzinfo=timezone), True
    zone = re.search(r';TZID=(?:"([^"]+)"|([^;]+))', key)
    source = ZoneInfo('UTC') if value.endswith('Z') else timezone
    if zone and not value.endswith('Z'):
        source = ZoneInfo(zone[1] or zone[2])
    instant = datetime.strptime(value.removesuffix('Z'), '%Y%m%dT%H%M%S')
    return instant.replace(tzinfo=source).astimezone(timezone), False


def read_calendar(path: str | Path, timezone: ZoneInfo) -> tuple[Event, ...]:
    return parse_calendar(Path(path).read_text(encoding='utf-8-sig'), timezone)


def parse_calendar(raw: str, timezone: ZoneInfo) -> tuple[Event, ...]:
    raw = raw.replace('\r\n', '\n').replace('\r', '\n')
    events = []
    fields = None
    attendees = []
    nested = 0
    for line in re.sub(r'\n[ \t]', '', raw).splitlines():
        key, _, value = line.partition(':')
        if line == 'BEGIN:VEVENT':
            fields = {}
            attendees = []
        elif fields is None:
            continue
        elif line == 'END:VEVENT':
            if 'DTSTART' in fields and fields.get('STATUS', ('', ''))[1] != 'CANCELLED':
                start, all_day = _ics_datetime(*fields['DTSTART'], timezone)
                end = (_ics_datetime(*fields['DTEND'], timezone)[0] if 'DTEND' in fields
                       else start + timedelta(days=int(all_day)))
                categories = re.split(r'(?<!\\),', fields.get('CATEGORIES', ('', ''))[1])
                events.append(Event(
                    _ics_text(fields.get('SUMMARY', ('', 'Встреча'))[1]), start, end,
                    tuple(category_key(_ics_text(item)) for item in categories if item), all_day, tuple(attendees),
                ))
            fields = None
        elif key == 'BEGIN':
            nested += 1
        elif key == 'END':
            nested -= 1
        elif not nested:
            field = key.partition(';')[0]
            if field == 'ATTENDEE':
                attendee = value.removeprefix('mailto:').strip()
                if attendee:
                    attendees.append(_ics_text(attendee))
                if name := re.search(r';CN=(?:"([^"]+)"|([^;]+))', key):
                    attendees.append(_ics_text(name[1] or name[2]))
            if field == 'CATEGORIES' and field in fields:
                value = fields[field][1] + ',' + value
            fields[field] = (key, value)
    return tuple(events)


def read_overdue(path: str | Path, today: date) -> tuple[Task, ...]:
    overdue = (Task(task.title, task.owner, task.due)
               for task in overdue_by_date(read_tasks(path), today))
    return tuple(sorted(overdue, key=lambda task: task.due))


def pending_mail(inbox: list[Email], today: date, profile: Profile,
                 resolved: set[str]) -> list[Email]:
    def received(email: Email) -> datetime:
        if email.received.tzinfo is None:
            return email.received.replace(tzinfo=profile.timezone)
        return email.received.astimezone(profile.timezone)

    cutoff = datetime.combine(today, profile.morning_at, profile.timezone)
    return sorted((email for email in inbox if email.id not in resolved and received(email) <= cutoff),
                  key=received)


def build_plan(today: date, profile: Profile, calendar: str | Path | None, tasks: str | Path | None,
               triaged: list[tuple[Email, Decision]], *, resolved: set[str] | None = None,
               assignments: tuple[Assignment, ...] = (), extra_events: tuple[Event, ...] = (),
               organization: Organization = Organization(()), protocols: tuple[Protocol, ...] = ()) -> MorningPlan:
    start = datetime.combine(today, time.min, profile.timezone)
    end = start + timedelta(days=1)
    events = read_calendar(calendar, profile.timezone) if calendar else ()
    day_events = sorted(
        (event for event in (*events, *extra_events)
         if event.start < end and (event.end > start or event.end == event.start == start)),
        key=lambda event: event.start,
    )
    meetings = []
    protected = []
    for event in day_events:
        if set(event.categories).intersection(profile.protected_categories):
            protected.append(event)
        else:
            meetings.append(event)

    conflicts = [(block, event) for block in protected for event in meetings
                 if block.start < event.end and event.start < block.end]
    for slot in profile.protected_slots:
        if today.weekday() not in slot.weekdays:
            continue
        block = Event(slot.title, datetime.combine(today, slot.start, profile.timezone),
                      datetime.combine(today, slot.end, profile.timezone))
        protected.append(block)
        for event in day_events:
            if block.start < event.end and event.start < block.end:
                conflicts.append((block, event))

    decisions = {email.id: decision for email, decision in triaged}
    groups: dict[tuple[str, str, str], list[Email]] = {}
    for email in pending_mail([email for email, _ in triaged], today, profile, resolved or set()):
        groups.setdefault(mail_key(email), []).append(email)
    approvals = []
    counts = {}
    for group in groups.values():
        email = next((item for item in group if decisions[item.id].action == Action.ASK), None)
        if email is not None:
            approvals.append((email, decisions[email.id]))
            counts[email.id] = len(group)
    approvals.sort(key=lambda item: item[0].received.replace(
        tzinfo=item[0].received.tzinfo or profile.timezone))
    snapshot = read_tasks(tasks) if tasks else ()
    leader_tasks = owned_open(snapshot, profile.name)
    overdue = [Task(task.title, task.owner, task.due) for task in overdue_by_date(snapshot, today)]
    recurring = []
    for task in assignments:
        if not task.active:
            continue
        if task.meeting_count > 1:
            recurring.append(task)
        due, _ = task.deadline
        if task.overdue(today):
            overdue.append(Task(task.title, task.owner or 'исполнитель не указан', due))
    recurring.sort(key=lambda task: (-task.meeting_count, task.deadline[0] or date.max, task.title))
    return MorningPlan(today, profile.name, tuple(meetings),
                       tuple(sorted(protected, key=lambda event: event.start)), tuple(conflicts),
                       tuple(approvals), tuple(sorted(overdue, key=lambda task: task.due)),
                       tuple(recurring), leader_tasks, counts,
                       commitments(today, profile, assignments, protocols, snapshot),
                       meeting_reminders(today, tuple(day_events), snapshot, assignments, organization))


def render_telegram_html(plan: MorningPlan) -> tuple[str, ...]:
    """Возвращает сообщения в формате Telegram HTML, по 4096 символов видимого текста."""
    current = []
    messages = []
    length = 0

    def append(value: str, *, bold: bool = False) -> None:
        nonlocal length
        value = ' '.join(value.split())
        if len(value) > 1000:
            value = value[:999] + '…'
        size = len(value.encode('utf-16-le')) // 2
        if current and length + size > 4096:
            messages.append('\n'.join(current))
            current.clear()
            length = 0
        encoded = escape(value, quote=False)
        current.append(f'<b>{encoded}</b>' if bold else encoded)
        length += size + 1

    def event_line(event: Event) -> str:
        if event.all_day:
            return f'Весь день — {event.title}'
        start = max(event.start, datetime.combine(plan.today, time.min, event.start.tzinfo))
        next_day = datetime.combine(plan.today + timedelta(days=1), time.min, event.end.tzinfo)
        end = '24:00' if event.end >= next_day else event.end.strftime('%H:%M')
        interval = start.strftime('%H:%M')
        if event.start != event.end:
            interval += f'–{end}'
        return f'{interval} — {event.title}'

    def group(title: str, lines: list[str]) -> None:
        append('')
        append(title, bold=True)
        for line in lines or ['Нет.']:
            append(line)

    append(f'План на {plan.today:%d.%m.%Y} · {plan.leader}', bold=True)
    group('Встречи', [event_line(event) for event in plan.meetings])
    group('Защищённые блоки', [event_line(event) for event in plan.protected] + [
        f'Конфликт: «{block.title}» пересекается с «{event.title}».' for block, event in plan.conflicts
    ])
    group('Ждут вашего решения', [
        f'{email.id} · {email.subject}{copies_label(plan.approval_counts.get(email.id, 1))} — {decision.reason}'
        for email, decision in plan.approvals
    ])
    group('Ваши открытые задачи', [
        f'{task.due or "без срока"} · {task.title}' for task in plan.leader_tasks
    ])
    group('Повторно всплывающие задачи', [
        f'Встреч: {task.meeting_count} · {task.title} · {task.owner or "исполнитель не указан"} · '
        f'срок {task.deadline[0] or task.deadline[1] or "не указан"}'
        for task in plan.recurring
    ])
    owned = {(task.title, task.owner, task.due) for task in plan.leader_tasks}
    group('Просроченные задачи', [
        f'{task.due:%d.%m} — {task.title} · {task.owner}' for task in plan.overdue
        if (task.title, task.owner, task.due) not in owned
    ])
    if plan.commitments:
        group('Ваши обещания по протоколам', [commitment.line() for commitment in plan.commitments])
    if plan.meeting_reminders:
        group('Что уточнить перед встречами', [reminder.line() for reminder in plan.meeting_reminders])
    messages.append('\n'.join(current))
    return tuple(messages)


def main() -> int:
    parser = argparse.ArgumentParser(description='План дня в формате Telegram HTML')
    parser.add_argument('--today', type=date.fromisoformat, required=True, help='ГГГГ-ММ-ДД')
    parser.add_argument('--dataset', type=Path, default=DATASET)
    parser.add_argument('--profile', type=Path, default=DEFAULT_PROFILE)
    add_mode_arguments(parser)
    parser.add_argument('--corrections', type=Path)
    parser.add_argument('--resolved', action='append', default=[], metavar='EMAIL_ID')
    parser.add_argument('--registry', type=Path, help='SQLite-реестр утверждённых поручений')
    parser.add_argument('--protocols', type=Path, help='Архив протоколов')
    args = parser.parse_args()
    try:
        mode, provider = mode_and_provider(args.mode, args.provider)
    except ValueError as exc:
        parser.error(str(exc))
    profile = load_profile(args.profile)
    organization = Organization.load(args.dataset / 'org_structure.csv')
    inbox = pending_mail(read_inbox(args.dataset / 'inbox.csv'), args.today, profile, set(args.resolved))
    with Corrections(args.corrections or ':memory:') as corrections:
        triage = Triage(profile, organization, provider, corrections, mode=mode)
        triaged = [(email, triage.classify(email)) for email in inbox]
    assignments = ()
    if args.registry is not None:
        if not args.registry.is_file():
            parser.error(f'Реестр не найден: {args.registry}')
        with Registry(args.registry, profile, HashEmbeddings()) as registry:
            assignments = registry.assignments(args.today)
    plan = build_plan(args.today, profile, args.dataset / 'calendar.ics', args.dataset / 'tasks.csv',
                      triaged, assignments=assignments, organization=organization,
                      protocols=tuple(read_protocols(args.protocols)) if args.protocols else ())
    print('\n\n'.join(render_telegram_html(plan)))
    return int(any(decision.source == 'provider_error' for _, decision in triaged))


if __name__ == '__main__':
    raise SystemExit(main())
