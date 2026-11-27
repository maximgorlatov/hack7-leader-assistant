from __future__ import annotations

import re
from datetime import date
from typing import TYPE_CHECKING

from .dates import relative_day
from .models import normalize

if TYPE_CHECKING:
    from .service import Service

ADDRESSED = re.compile(r'\bагент[\s,!:—-]+(.+)', re.I)
WRAPUP = re.compile(r'подведи (?:итог|итоги)(?: встречи)?[.!]?', re.I)
CLOSING_CONFIRMATION = re.compile(
    r'\bагент(?:\s+ивана(?:\s+петрова)?)?(?:\s*[,!:—-]\s*|\s+)все\s+подтверждаете[.?!]*$'
)
CLOSING_REPLY = ('Да, подтверждаю. Всё задокументировал, протокол и поручения '
                 'передам Ивану на утверждение.')
# «Раздайте/раскидайте задачи ответственным», «вы знаете, кто за что» — без вопросов, коротко подтвердить.
DISTRIBUTE = re.compile(r'(разда|раскида|распредел|разошл|рассыла|отправ)\w*\s+(?:\w+\s+){0,4}?'
                        r'(ответственн|исполнител|по людям|всем|кому)|кто за что', re.I)
DISTRIBUTE_REPLY = ('Да, понял. Кто за что отвечает, знаю: раздам задачи ответственным, '
                    'а протокол с поручениями Иван получит сразу после встречи.')
REMIND = re.compile(r'напомни (?:исполнителю )?(?:о задаче |про задачу )?(.+?)\s+(?:до|к)\s+(.+)', re.I)
DEADLINE = re.compile(r'(?:какой срок (?:у|по)|когда срок у) (?:задачи|задаче) (.+)', re.I)
MONTHS = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа',
          'сентября', 'октября', 'ноября', 'декабря')


def confirms_meeting_close(utterance: str) -> bool:
    return CLOSING_CONFIRMATION.search(normalize(utterance)) is not None


def asks_to_distribute(utterance: str) -> bool:
    return DISTRIBUTE.search(normalize(utterance)) is not None


def _date(value: str, today: date) -> date | None:
    value = normalize(value).rstrip('.!?')
    try:
        if resolved := relative_day(value, today):
            return resolved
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
        return service.meeting_request(meeting_id, request, 'remind_internal', title.strip('«»" '),
                                       _date(when, service.today()))
    if match := DEADLINE.fullmatch(request):
        return service.meeting_request(meeting_id, request, 'deadline', match[1].rstrip('.?!').strip('«»" '))
    return service.meeting_request(meeting_id, request, 'clarify')
