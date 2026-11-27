from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, time
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from .models import Action, Email, category_key, normalize

WEEKDAYS = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')
DEFAULT_ROUTES = {
    'sales': 'директор по продажам',
    'service': 'руководитель клиентского сервиса',
    'access': 'ассистент направления',
}


@dataclass(frozen=True)
class Rule:
    action: Action
    reason: str
    categories: tuple[str, ...] = ()
    sender_roles: tuple[str, ...] = ()
    patterns: tuple[str, ...] = ()
    route: str | None = None

    def matches(self, email: Email, sender_role: str) -> bool:
        if self.categories and category_key(email.category) not in self.categories:
            return False
        if self.sender_roles and normalize(sender_role) not in self.sender_roles:
            return False
        if self.patterns:
            text = normalize(f'{email.subject} {email.body}')
            return any(re.search(pattern, text) for pattern in self.patterns)
        return True


@dataclass(frozen=True)
class ProtectedSlot:
    title: str
    weekdays: tuple[int, ...]
    start: time
    end: time


@dataclass(frozen=True)
class TimeAssumptions:
    minutes_per_email: int = 2
    minutes_per_meeting: int = 30
    minutes_per_protocol: int = 15
    delegated_meetings_per_week: int = 0
    minutes_per_plan: int = 10
    minutes_per_reminder: int = 3
    employee_hour_rub: int = 0


@dataclass(frozen=True)
class CalendarProtection:
    strategy_minutes: int = 0
    one_on_one_minutes: int = 0
    employees: tuple[str, ...] = ()
    briefing_before_minutes: int = 15
    work_start: time = time(9)
    work_end: time = time(18)


@dataclass(frozen=True)
class Profile:
    id: str
    name: str
    goals: tuple[str, ...]
    never_without_confirmation: tuple[str, ...]
    allowed_without_confirmation: tuple[str, ...]
    channels: dict[str, str]
    rhythm: dict[str, str]
    style: str
    timezone: ZoneInfo
    morning_at: time
    protected_categories: tuple[str, ...]
    protected_slots: tuple[ProtectedSlot, ...]
    approval_rules: tuple[Rule, ...]
    routing_rules: tuple[Rule, ...]
    routes: dict[str, str]
    expense_limit_rub: int = 0
    reminder_days: int = 2
    vip_senders: tuple[str, ...] = ()
    always_ask: tuple[str, ...] = ()
    time_assumptions: TimeAssumptions = TimeAssumptions()
    operations_assignee: str | None = None
    autonomy_threshold: int = 10
    meeting_promises: tuple[str, ...] = ()
    telegram_users: tuple[int, ...] = ()
    telegram_chat: int | None = None
    calendar_protection: CalendarProtection = CalendarProtection()
    require_expense_confirmation: bool = False
    mail_priorities: tuple[str, ...] = ()


def _nonnegative_int(value: object, field: str, maximum: int) -> int:
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError(f'{field}: ожидается целое число от 0 до {maximum}')
    return value


def _strings(value: object, field: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ValueError(f'{field}: ожидается список непустых строк')
    return tuple(value)


def _string_map(value: object, field: str) -> dict[str, str]:
    if not isinstance(value, dict) or any(
        not isinstance(item, str) or not item.strip()
        for pair in value.items() for item in pair
    ):
        raise ValueError(f'{field}: ожидаются текстовые ключи и значения')
    return value.copy()


def _required(data: dict, field: str) -> str:
    value = data.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field}: ожидается непустая строка')
    return value.strip()


def _clock(value: str) -> time:
    if not re.fullmatch(r'[0-9]{1,2}:[0-9]{2}', value):
        raise ValueError(f'Некорректное время {value!r}, ожидается ЧЧ:ММ')
    return time(*map(int, value.split(':')))


def _rules(items: list[dict], routes: dict[str, str], *, approval: bool) -> tuple[Rule, ...]:
    rules = []
    for item in items:
        action = Action.ASK if approval else Action(_required(item, 'action'))
        categories = tuple(map(category_key, _strings(item.get('categories', []), 'categories')))
        roles = tuple(map(normalize, _strings(item.get('sender_roles', []), 'sender_roles')))
        patterns = _strings(item.get('patterns', []), 'patterns')
        if not (categories or roles or patterns):
            raise ValueError('Правилу нужен хотя бы один критерий')
        for pattern in patterns:
            re.compile(pattern)
        route = item.get('route')
        if action == Action.DELEGATE and route not in routes:
            raise ValueError(f'Маршрут делегирования {route!r} отсутствует в routes')
        if action != Action.DELEGATE and route is not None:
            raise ValueError('Маршрут допустим только для делегирования')
        rules.append(Rule(action, _required(item, 'reason'), categories, roles, patterns, route))
    return tuple(rules)


def _slots(items: list[dict]) -> tuple[ProtectedSlot, ...]:
    slots = []
    for item in items:
        days = _strings(item.get('weekdays', []), 'weekdays')
        start = _clock(_required(item, 'start'))
        end = _clock(_required(item, 'end'))
        if not days or any(day not in WEEKDAYS for day in days) or start >= end:
            raise ValueError('У защищённого блока нужны дни недели и начало раньше конца')
        slots.append(ProtectedSlot(_required(item, 'title'), tuple(WEEKDAYS.index(d) for d in days), start, end))
    return tuple(slots)


def _markdown(text: str, path: Path) -> dict:
    front_matter = re.match(r'\A---\s*\n(.*?)\n---[ \t]*(?:\n|$)', text, re.S)
    if front_matter:
        return yaml.safe_load(front_matter[1])

    sections = {}
    for section in re.split(r'(?m)^## +', text)[1:]:
        title, _, body = section.partition('\n')
        sections[normalize(title)] = body.strip()

    def section(prefix: str) -> str:
        return next((body for title, body in sections.items() if title.startswith(prefix)), '')

    def bullets(body: str) -> list[str]:
        return re.findall(r'(?m)^\s*(?:[-*]|[0-9]+\.)\s+(.+)', body)

    intro = next((line for line in text.splitlines() if line.strip() and not line.startswith('#')), '')
    name = re.split(r'\s+[—–-]\s+', intro, maxsplit=1)[0].strip()
    channels = {}
    rhythm = {}
    for line in bullets(section('каналы')):
        if line.startswith('Ритм:'):
            times = re.findall(r'[0-9]{1,2}:[0-9]{2}', line)
            if times:
                rhythm['morning'] = times[0]
            if len(times) > 1:
                rhythm['weekly'] = line.partition(',')[2].strip().rstrip('.') or times[1]
            continue
        label, _, value = line.partition(' — ')
        if value:
            channels[label] = value.rstrip('.')
    return {
        'id': path.stem,
        'name': name,
        'goals': bullets(section('цели')),
        'mail_priorities': bullets(section('куда направить')),
        'never_without_confirmation': bullets(section('никогда без подтверждения')),
        'allowed_without_confirmation': bullets(section('можно без подтверждения')),
        'channels': channels,
        'rhythm': rhythm,
        'style': section('стиль общения'),
    }


def load_profile(path: str | Path) -> Profile:
    path = Path(path)
    text = path.read_text(encoding='utf-8-sig')
    if path.suffix.lower() in ('.md', '.markdown'):
        data = _markdown(text, path)
    elif path.suffix.lower() in ('.yaml', '.yml'):
        data = yaml.safe_load(text)
    else:
        raise ValueError(f'Формат профиля должен быть YAML или Markdown: {path}')
    return profile_from_data(data)


def profile_from_data(data: dict) -> Profile:
    if not isinstance(data, dict):
        raise ValueError('Профиль должен содержать словарь настроек')

    routes = _string_map(data.get('routes', DEFAULT_ROUTES), 'routes')
    operations_assignee = data.get('operations_assignee')
    if operations_assignee is not None and not isinstance(operations_assignee, str):
        raise ValueError('operations_assignee: укажите имя, должность или ID сотрудника')
    rhythm = _string_map(data.get('rhythm', {}), 'rhythm')
    authority = data.get('authority', {})
    if not isinstance(authority, dict):
        raise ValueError('authority: ожидается словарь полномочий')
    estimates = data.get('time_assumptions', {})
    if not isinstance(estimates, dict):
        raise ValueError('time_assumptions: ожидается словарь допущений')
    defaults = TimeAssumptions()
    autonomy_threshold = _nonnegative_int(data.get('autonomy_threshold', 10),
                                          'autonomy_threshold', (2**63 - 1))
    if not autonomy_threshold:
        raise ValueError('autonomy_threshold: порог должен быть не меньше 1')
    meeting_promises = _strings(authority.get('meeting_promises', []), 'authority.meeting_promises')
    if set(meeting_promises) - {'remind_internal'}:
        raise ValueError('authority.meeting_promises: доступно remind_internal')
    telegram_users = data.get('telegram_users', [])
    if not isinstance(telegram_users, list) or any(type(user) is not int or user <= 0 for user in telegram_users):
        raise ValueError('telegram_users: укажите список положительных Telegram user_id.')
    telegram_chat = data.get('telegram_chat')
    if telegram_chat is not None:
        if not _nonnegative_int(telegram_chat, 'telegram_chat', 2**52 - 1):
            raise ValueError('Укажите положительный ID личного чата Telegram.')
    protection = data.get('calendar_protection', {})
    if not isinstance(protection, dict):
        raise ValueError('calendar_protection: ожидается словарь')
    work_start = _clock(protection.get('work_start', '09:00'))
    work_end = _clock(protection.get('work_end', '18:00'))
    if work_start >= work_end:
        raise ValueError('Начало рабочего дня должно быть раньше конца.')
    strict_expenses = authority.get('require_expense_confirmation', False)
    if type(strict_expenses) is not bool:
        raise ValueError('require_expense_confirmation: ожидается true или false')
    return Profile(
        telegram_chat=telegram_chat,
        require_expense_confirmation=strict_expenses,
        calendar_protection=CalendarProtection(
            strategy_minutes=_nonnegative_int(protection.get('strategy_minutes', 0), 'strategy_minutes', 2400),
            one_on_one_minutes=_nonnegative_int(protection.get('one_on_one_minutes', 0), 'one_on_one_minutes', 2400),
            employees=_strings(protection.get('employees', []), 'calendar_protection.employees'),
            briefing_before_minutes=_nonnegative_int(protection.get('briefing_before_minutes', 15),
                                                    'briefing_before_minutes', 1440),
            work_start=work_start, work_end=work_end,
        ),
        id=_required(data, 'id'),
        name=_required(data, 'name'),
        goals=_strings(data.get('goals', []), 'goals'),
        mail_priorities=_strings(data.get('mail_priorities', []), 'mail_priorities'),
        never_without_confirmation=_strings(data.get('never_without_confirmation', []), 'never_without_confirmation'),
        allowed_without_confirmation=_strings(data.get('allowed_without_confirmation', []), 'allowed_without_confirmation'),
        channels=_string_map(data.get('channels', {}), 'channels'),
        rhythm=rhythm,
        style=str(data.get('style', '')),
        timezone=ZoneInfo(data.get('timezone', 'Europe/Moscow')),
        morning_at=_clock(rhythm.get('morning', '08:30')),
        protected_categories=tuple(map(category_key, _strings(
            data.get('protected_categories', ['стратегия', 'один на один', 'клиент', 'партнёр']),
            'protected_categories',
        ))),
        protected_slots=_slots(data.get('protected_slots', [])),
        approval_rules=_rules(data.get('approval_rules', []), routes, approval=True),
        routing_rules=_rules(data.get('routing_rules', []), routes, approval=False),
        routes=routes,
        operations_assignee=operations_assignee.strip() if operations_assignee is not None else None,
        expense_limit_rub=_nonnegative_int(authority.get('expense_limit_rub', 0),
                                           'authority.expense_limit_rub', (2**63 - 1) // 100),
        reminder_days=_nonnegative_int(data.get('reminder_days', 2), 'reminder_days', date.max.toordinal()),
        autonomy_threshold=autonomy_threshold,
        meeting_promises=meeting_promises,
        telegram_users=tuple(dict.fromkeys(telegram_users)),
        vip_senders=_strings(data.get('vip_senders', []), 'vip_senders'),
        always_ask=_strings(data.get('always_ask', []), 'always_ask'),
        time_assumptions=TimeAssumptions(**{
            key: _nonnegative_int(estimates.get(key, default), key, 1_000_000 if key == 'employee_hour_rub' else 1440)
            for key, default in vars(defaults).items()
        }),
    )
