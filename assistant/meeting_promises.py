from __future__ import annotations

import re
from datetime import date, timedelta
from typing import TYPE_CHECKING

from .models import normalize

if TYPE_CHECKING:
    from .service import Service

ADDRESSED = re.compile(r'\bпомощник[\s,!:—-]+(.+)', re.I)
WRAPUP = re.compile(r'подведи (?:итог|итоги)(?: встречи)?[.!]?', re.I)
REMIND = re.compile(r'напомни (?:исполнителю )?(?:о задаче |про задачу )?(.+?)\s+(?:до|к)\s+(.+)', re.I)
DEADLINE = re.compile(r'(?:какой срок (?:у|по)|когда срок у) (?:задачи|задаче) (.+)', re.I)
MONTHS = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа',
          'сентября', 'октября', 'ноября', 'декабря')


def _date(value: str, today: date) -> date | None:
    value = normalize(value).rstrip('.!?')
    days = {'сегодня': 0, 'завтра': 1, 'послезавтра': 2}
    try:
        if value in days:
            return today + timedelta(days=days[value])
        if match := re.fullmatch(r'([0-9]{1,2})\.([0-9]{1,2})(?:\.([0-9]{4}))?', value):
            return date(int(match[3] or today.year), int(match[2]), int(match[1]))
        if match := re.fullmatch(r'([0-9]{1,2}) ([а-я]+)(?: ([0-9]{4})(?: года)?)?', value):
            return date(int(match[3] or today.year), MONTHS.index(match[2]) + 1, int(match[1]))
        return date.fromisoformat(value)
    except (ValueError, OverflowError):
        return None


def answer_meeting_request(service: Service, meeting_id: str, request: str) -> str:
    request = ' '.join(request.split()).strip()
    if match := REMIND.fullmatch(request):
        title, when = match.groups()
        today = service.clock().astimezone(service.profile.timezone).date()
        return service.meeting_request(meeting_id, request, 'remind_internal', title.strip('«»" '), _date(when, today))
    if match := DEADLINE.fullmatch(request):
        return service.meeting_request(meeting_id, request, 'deadline', match[1].rstrip('.?!').strip('«»" '))
    return service.meeting_request(meeting_id, request, 'clarify')
