from __future__ import annotations

import argparse
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from html import escape, unescape
from pathlib import Path
from zoneinfo import ZoneInfo

from .corrections import Corrections
from .embeddings import HashEmbeddings
from .mail_groups import mail_key
from .dates import moscow_today
from .models import DATASET, DEFAULT_PROFILE, Action, Email, Organization, category_key
from .profile import Profile, load_profile
from .proactive import Commitment, MeetingReminder, commitments, meeting_reminders
from .protocols import Protocol, read_protocols
from .registry import Assignment, Registry
from .tasks import TaskRecord, overdue_by_date, owned_open, read_tasks
from .triage import Decision, Triage, add_mode_arguments, mode_and_provider

WEEKDAYS = ('понедельник', 'вторник', 'среду', 'четверг', 'пятницу', 'субботу', 'воскресенье')
MONTHS = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа',
          'сентября', 'октября', 'ноября', 'декабря')
SHORT_MONTHS = ('янв', 'фев', 'мар', 'апр', 'мая', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек')
DISPLAY_DATE = re.compile(r'(?<!\w)(?:\d{4}-\d{2}-\d{2}(?:T(?=\d{2}:\d{2})|(?!\w))|\d{2}\.\d{2}\.\d{4}(?!\w))')
COMMITMENTS_TITLE = '📌 Обещания и поручения из протоколов'
MEETING_REMINDERS_TITLE = '🔔 Что уточнить перед встречами'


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
    protection_offered: bool = False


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


def build_plan(today: date, profile: Profile, calendar: str | Path | None,
               tasks: str | Path | tuple[TaskRecord, ...] | None,
               triaged: list[tuple[Email, Decision]], *, resolved: set[str] | None = None,
               assignments: tuple[Assignment, ...] = (), extra_events: tuple[Event, ...] = (),
               organization: Organization = Organization(()), protocols: tuple[Protocol, ...] = ()) -> MorningPlan:
    start = datetime.combine(today, time.min, profile.timezone)
    end = start + timedelta(days=1)
    events = read_calendar(calendar, profile.timezone) if calendar else ()
    day_events = sorted(
        (event for event in (*events, *extra_events)
         if event.start < end and (event.end > start or start <= event.end == event.start)),
        key=lambda event: event.start,
    )
    meetings = []
    protected = []
    for event in day_events:
        if set(event.categories).intersection((*profile.protected_categories, 'стратегия', 'один_на_один')):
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
        if any(item.start == block.start and item.end == block.end for item in protected):
            continue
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
    snapshot = read_tasks(tasks) if isinstance(tasks, (str, Path)) else tasks or ()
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


def day_label(day: date, *, full: bool = False) -> str:
    months = MONTHS if full else SHORT_MONTHS
    return f'{day.day} {months[day.month - 1]}'


def humanize_dates(value: str) -> str:
    def replace_date(match: re.Match) -> str:
        token = match[0]
        try:
            day = datetime.strptime(token, '%d.%m.%Y').date() if '.' in token else date.fromisoformat(token[:10])
        except ValueError:
            return token
        return f'{day_label(day)} {day.year}' + (' в ' if token.endswith('T') else '')

    return DISPLAY_DATE.sub(replace_date, value)


def compact_text(value: str, limit: int) -> str:
    value = ' '.join(humanize_dates(value).split())
    if len(value) <= limit:
        return value
    prefix = value[:limit - 1]
    # Keep short words intact, but still cap long tokens such as URLs.
    before_space = prefix.rpartition(' ')[0]
    if not value[len(prefix)].isspace() and len(before_space) >= limit * .75:
        prefix = before_space
    return prefix.rstrip() + '…'


def telegram_visible_text(value: str) -> str:
    return unescape(re.sub(r'</?(?:b|i|code|blockquote(?: expandable)?)>', '', value))


def telegram_html_pages(lines: list[str]) -> tuple[str, ...]:
    """Pack balanced HTML lines into messages within Telegram's text limit."""
    current = []
    messages = []
    length = 0
    for line in lines:
        size = len(telegram_visible_text(line).encode('utf-16-le')) // 2
        if current and length + 1 + size > 4096:
            messages.append('\n'.join(current))
            current.clear()
            length = 0
        length += bool(current) + size
        current.append(line)
    if current:
        messages.append('\n'.join(current))
    return tuple(messages)


def _quantity(count: int, forms: tuple[str, str, str]) -> str:
    last = count % 10
    if 11 <= count % 100 <= 14:
        form = forms[2]
    elif last == 1:
        form = forms[0]
    elif 2 <= last <= 4:
        form = forms[1]
    else:
        form = forms[2]
    return f'{count} {form}'


def render_plan_summary(plan: MorningPlan) -> str:
    counts = []
    if plan.meetings:
        counts.append(_quantity(len(plan.meetings), ('встреча', 'встречи', 'встреч')))
    if plan.approvals:
        counts.append(_quantity(len(plan.approvals), ('решение', 'решения', 'решений')))
    if plan.overdue:
        counts.append(f'{len(plan.overdue)} просрочено')
    if not counts:
        if plan.protected:
            counts.append('Есть фокус-время')
        if plan.leader_tasks:
            counts.append(_quantity(len(plan.leader_tasks), ('ваша задача', 'ваши задачи', 'ваших задач')))
        if plan.recurring:
            counts.append(_quantity(len(plan.recurring), ('повторная задача', 'повторные задачи', 'повторных задач')))
        if plan.commitments:
            counts.append('Есть сроки по протоколам')
        if plan.meeting_reminders:
            counts.append('Есть вопросы к встречам')
    title = f'☀️ <b>План на {WEEKDAYS[plan.today.weekday()]}, {day_label(plan.today, full=True)}</b>'
    return title + '\n' + (' · '.join(counts) or 'На сегодня всё спокойно.')


def render_telegram_html(plan: MorningPlan) -> tuple[str, ...]:
    lines = render_plan_summary(plan).splitlines()

    def display(value: str, limit: int = 180) -> str:
        return escape(compact_text(value, limit), quote=False)

    def event_line(event: Event) -> str:
        if event.all_day:
            return f'<i>Весь день</i> — {display(event.title)}'
        start = max(event.start, datetime.combine(plan.today, time.min, event.start.tzinfo))
        next_day = datetime.combine(plan.today + timedelta(days=1), time.min, event.end.tzinfo)
        end = '24:00' if event.end >= next_day else event.end.strftime('%H:%M')
        interval = start.strftime('%H:%M')
        if event.start != event.end:
            interval += f'–{end}'
        return f'<code>{interval}</code> — {display(event.title)}'

    def due_label(due: date) -> str:
        day = day_label(due)
        if due.year != plan.today.year:
            day += f' {due.year}'
        late = (plan.today - due).days
        return f'{day}, просрочено на {late} дн' if late > 0 else f'до {day}'

    def approval_line(email: Email) -> str:
        subject = display(email.subject, 66) or 'Без темы'
        sender = display(email.from_name, 48) or 'Отправитель не указан'
        body = re.sub(r'^(?:Коллеги|Здравствуйте|Добрый день),\s*', '', email.body.lstrip(), flags=re.I)
        preview = display(body, 72)
        details = f', {preview}' if preview else ''
        count = plan.approval_counts.get(email.id, 1)
        copies = f' ·×{count}' if count > 1 else ''
        return f'<b>{subject}</b> — {sender}{details}{copies}'

    def group(title: str, items: list[str], *, subtitle: str = '') -> None:
        if items:
            lines.extend(('', f'<b>{title}</b>'))
            if subtitle:
                lines.append(f'<i>{subtitle}</i>')
            lines.extend(items)

    group('📅 Встречи', [event_line(event) for event in plan.meetings])
    group('🛡 Фокус-время', [event_line(event) for event in plan.protected] + [
        f'⚠️ «{display(block.title)}» пересекается с «{display(event.title)}»'
        for block, event in plan.conflicts
    ])
    group('✋ Нужно ваше решение', [approval_line(email) for email, _ in plan.approvals],
          subtitle='Эти письма требуют вашего подтверждения.')
    group('✅ Ваши задачи', [
        f'{display(task.title)} · {due_label(task.due) if task.due else "без срока"}' for task in plan.leader_tasks
    ])
    owned = {(task.title, task.owner, task.due) for task in plan.leader_tasks}
    group('⚠️ Просрочено у команды', [
        f'{display(task.title)} — {display(task.owner, 80)} · {due_label(task.due)}' for task in plan.overdue
        if (task.title, task.owner, task.due) not in owned
    ])
    recurring = []
    for task in plan.recurring:
        due, note = task.deadline
        owner = f' — {display(task.owner, 80)}' if task.owner else ''
        deadline = due_label(due) if due else display(note or 'без срока', 80)
        meetings = _quantity(task.meeting_count, ('встреча', 'встречи', 'встреч'))
        recurring.append(f'{display(task.title)}{owner} · {meetings} · {deadline}')
    group('🔁 Повторно всплывают', recurring)
    group(COMMITMENTS_TITLE, [
        f'{"Вы обещали" if item.promised else "За вами закреплено"} <b>«{display(item.title)}»</b>'
        f' · {due_label(item.due)} · {display(item.source.meeting, 100)}'
        for item in plan.commitments
    ])
    group(MEETING_REMINDERS_TITLE, [
        f'<code>{item.event.start:%H:%M}</code> — <b>{display(item.event.title)}</b>\n'
        f'{display(item.task_title)} — {display(item.owner, 80)} · {due_label(item.due)}\n'
        f'<i>{display(item.basis)}</i>'
        for item in plan.meeting_reminders
    ])
    return telegram_html_pages(lines)


def main() -> int:
    from .demo_data import DemoData

    parser = argparse.ArgumentParser(description='План дня в формате Telegram HTML')
    parser.add_argument('--today', type=date.fromisoformat, default=moscow_today(), help='ГГГГ-ММ-ДД')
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
    data = DemoData(args.dataset, args.today)
    inbox = pending_mail(data.inbox(), args.today, profile, set(args.resolved))
    with Corrections(args.corrections or ':memory:') as corrections:
        triage = Triage(profile, organization, provider, corrections, mode=mode)
        triaged = [(email, triage.classify(email)) for email in inbox]
    assignments = ()
    if args.registry is not None:
        if not args.registry.is_file():
            parser.error(f'Реестр не найден: {args.registry}')
        with Registry(args.registry, profile, HashEmbeddings()) as registry:
            assignments = registry.assignments(args.today)
    plan = build_plan(args.today, profile, None, data.tasks(),
                      triaged, assignments=assignments, organization=organization,
                      extra_events=data.calendar(profile.timezone),
                      protocols=tuple(read_protocols(args.protocols)) if args.protocols else ())
    print('\n\n'.join(render_telegram_html(plan)))
    return int(any(decision.source == 'provider_error' for _, decision in triaged))


if __name__ == '__main__':
    raise SystemExit(main())
