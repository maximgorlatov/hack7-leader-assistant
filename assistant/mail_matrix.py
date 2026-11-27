from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from enum import IntEnum

from .dates import relative_day
from .models import Action, Email, category_key, normalize
from .triage import Decision, EXTERNAL, PEOPLE, Triage


class Quadrant(IntEnum):
    STRATEGIC = 1
    CRITICAL = 2
    ROUTINE = 3
    DIGEST = 4


LABELS = {
    Quadrant.STRATEGIC: 'Важное · не срочное',
    Quadrant.CRITICAL: 'Важное · срочное',
    Quadrant.ROUTINE: 'Не важное · срочное',
    Quadrant.DIGEST: 'Не важное · не срочное',
}
URGENT = re.compile(r'(?<!не )\b(?:срочно|asap|urgent|немедленно)\b')
WEEKDAY = r'(?:понедельник\w*|вторник\w*|сред[уаы]|четверг\w*|пятниц[уаы]|суббот[уаы]|воскресень[ея])'
MONTHS = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа',
          'сентября', 'октября', 'ноября', 'декабря')
WHEN = (
    rf'(?:сегодня|завтра|послезавтра|{WEEKDAY}|\d{{4}}-\d{{2}}-\d{{2}}|'
    rf'\d{{1,2}}\.\d{{1,2}}(?:\.\d{{4}})?|\d{{1,2}} (?:{"|".join(MONTHS)})(?: \d{{4}})?)'
)
DEADLINE = re.compile(rf'\b(?:до|к|не позднее|срок\s*[:—-]?|дедлайн\s*[:—-]?)\s*({WHEN})(?!\w|\.\d)')
MEETING_DAY = re.compile(rf'\b(?:на|в)\s+({WHEN})(?=\s+\d{{1,2}}:\d{{2}})')
TODAY_REQUEST = re.compile(
    r'\b(?:нужно|нужен|ответ\w*|соглас\w*|подтверд\w*)\b[^.!?]{0,45}\b(?:сегодня|завтра)\b'
)
VIP_ROLES = {'руководитель руководителя', 'начальство', 'руководство', 'ключевой клиент', 'vip', 'vip-клиент'}
NO_DEADLINE = 'Явного срочного срока нет.'
UNKNOWN_DECISION = {'no_rule', 'provider_error'}


@dataclass(frozen=True)
class MatrixMark:
    quadrant: Quadrant
    reason: str
    question: str = ''


def _resolve_deadline(value: str, received: date) -> date | None:
    try:
        if resolved := relative_day(value, received):
            return resolved
        if '-' in value:
            return date.fromisoformat(value)
        if '.' in value:
            day, month, *year = value.split('.')
            return date(int(year[0]) if year else received.year, int(month), int(day))
        day, month, *year = value.split()
        result = date(int(year[0]) if year else received.year, MONTHS.index(month) + 1, int(day))
        if not year and result.month == 1 and received.month == 12:
            result = result.replace(year=received.year + 1)
        return result
    except (ValueError, OverflowError):
        return None


def _urgency(mail: Email, today: date, text: str, zone) -> tuple[bool, str]:
    if mail.urgent or URGENT.search(text):
        return True, 'Отправитель явно отметил срочность.'
    received = mail.received.replace(tzinfo=mail.received.tzinfo or zone).astimezone(zone).date()
    values = DEADLINE.findall(text)
    if category_key(mail.category) == 'календарь':
        values += MEETING_DAY.findall(text)
    values += [match.group().split()[-1] for match in TODAY_REQUEST.finditer(text)]
    dates = [day for value in values if (day := _resolve_deadline(value, received)) is not None]
    if dates:
        target = min(dates)
        return target <= today + timedelta(days=1), f'Ближайший срок в письме — {target:%d.%m.%Y}.'
    return False, NO_DEADLINE


def similarity_key(mail: Email) -> tuple[str, str, str]:
    return normalize(mail.from_email or mail.from_name), normalize(mail.subject), category_key(mail.category)


def classify_matrix(mail: Email, decision: Decision, triage: Triage, today: date,
                    learned: Quadrant | None = None) -> MatrixMark:
    profile = triage.profile
    category = category_key(mail.category)
    text = normalize(f'{mail.subject} {mail.body}')
    role = normalize(triage.organization.sender_role(mail, profile.id))
    vip = role in VIP_ROLES or normalize(mail.sender_role) in VIP_ROLES or bool(
        {normalize(mail.from_name), normalize(mail.from_email)} & set(map(normalize, profile.vip_senders))
    )
    urgent, timing = _urgency(mail, today, text, profile.timezone)
    approval = decision.action == Action.ASK and (learned is None or decision.source not in UNKNOWN_DECISION)
    priority = next((term for term in (*profile.mail_priorities, *profile.goals)
                     if category_key(term) == category or normalize(term) in text), '')
    if not priority:
        names = (name for goal in profile.goals for name in re.findall(r'«([^»]+)»', goal))
        priority = next((name for name in names if normalize(name) in text), '')
    important = approval or vip or bool(priority)
    if learned is not None:
        important = approval or learned in (Quadrant.STRATEGIC, Quadrant.CRITICAL)
        urgent = learned in (Quadrant.CRITICAL, Quadrant.ROUTINE)
        timing = 'Применена правка руководителя для похожего письма.'

    quadrant = ((Quadrant.CRITICAL if urgent else Quadrant.STRATEGIC) if important else
                (Quadrant.ROUTINE if urgent else Quadrant.DIGEST))
    importance = (decision.reason if approval else 'Приоритетный отправитель.' if vip else
                  f'Приоритет профиля «{priority}».' if priority else 'По профилю стратегический приоритет не найден.')
    question = ''
    if learned is None:
        if decision.reason.startswith(EXTERNAL) and category == 'приглашение' and not vip:
            question = 'Нужно понять, входит ли выступление в приоритеты руководителя.'
        elif decision.reason.startswith(PEOPLE) and 'оффер' in text and timing == NO_DEADLINE:
            question = 'Нужен ответ по офферу, но срок ответа кандидату не указан.'
        elif category in {'доступ', 'доступы'} and re.search(r'подтверждени\w* руководител\w*', text):
            question = 'Для выдачи доступа просят подтверждение, а срок и блокировка работы не указаны.'
        elif category == 'продажи' and role == 'клиент' and not vip and not priority:
            question = 'Запрос КП связан с продажами. Приоритет клиента и срок подготовки КП не указаны.'
        elif category in {'клиенты', 'жалоба'} and not vip and not urgent:
            question = 'Жалоба связана с целью по времени ответа, но срок и уровень эскалации неясны.'
        elif decision.source not in {
            'rule', 'mandatory', 'correction', 'leader_note', 'matrix_review',
        }:
            question = 'В профиле нет надёжного правила для этой темы и отправителя.'
    return MatrixMark(quadrant, f'{importance} {timing}', question)
