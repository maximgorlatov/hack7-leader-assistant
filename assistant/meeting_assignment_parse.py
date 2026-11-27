"""Parse spoken Russian delegation without generating recipients or deadlines."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .dates import relative_day
from .models import Organization, Person, normalize

_NAME = r'[а-яё-]+'
_SELECTOR = rf'(?:p\d+|{_NAME}(?: {_NAME}){{0,2}})'
_LINK = r'(?:\s*[-—–:]\s*|\s*,\s*|\s+)'
_ACTION = r'(?:пусть\s+|нужно\s+|прошу\s+)?[а-яё-]+(?:ть(?:ся)?|[еи]т|ют|ят)\b'
_LEAD = r'(?:поручи(?:ть|м)?|попроси(?:ть|м)?|передай|давай(?:те)?|и)\s+'
_MEETING = re.compile(
    r'\b(?:(?:следующ|повторн|итогов)(?:ая|ую|ий|ый)\s+(?:встреч[ау]|созвон)'
    r'|(?:встреч\w*|созвон)\s+(?:будет\s+)?(?:в |на |завтра\b|послезавтра\b|сегодня\b|пн\b|\d)'
    r'|(?:давай\w*\s+)?(?:встречаемся|встретимся|созвонимся)|собер[её]мся)\b', re.I,
)
_SENTENCE = re.compile(r'[.!?]+(?=\s|$)\s*|[;\n]+')
_DATE = re.compile(
    r'\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{2}(?:\.\d{4})?'
    r'|\d{1,2} (?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)'
    r'(?: \d{4})?|сегодня|завтра|послезавтра|понедельник(?:а)?|вторник(?:а)?|сред[ыуая]'
    r'|четверг(?:а)?|пятниц[уыа]|суббот[уыа]|воскресень[ея]|пн|вт|ср|чт|пт|сб|вс)\b', re.I,
)
_HOURS = ('ноль один два три четыре пять шесть семь восемь девять десять одиннадцать '
          'двенадцать тринадцать четырнадцать пятнадцать шестнадцать семнадцать восемнадцать '
          'девятнадцать двадцать').split()
_CLOCK = re.compile(
    rf'\b(?:\d{{1,2}}:\d{{2}}\b|(?:в|к|до)\s+(?:\d{{1,2}}(?![\d.:])|{"|".join(reversed(_HOURS))})'
    r'(?:\s+(?:час(?:а|ов)?|утра|дня|вечера))?\b)', re.I,
)
_VAGUE = re.compile(
    r'\b(?:или|либо|где-то|около|примерно|ориентировочно|ближе|на днях|вечер(?:ом|у)?|утр(?:ом|у)|после обеда|'
    r'до обеда|к обеду|в районе|на неделе|на следующей неделе|через|в первой половине дня|в конце\s+\w+)\b', re.I,
)
_SPOKEN_HOURS = '|'.join(_HOURS)
_DUE = re.compile(
    r'\s+(?:(?:срок|дедлайн)\s*[-—–:]?\s*|(?:не позднее|до|к|в срок до)\s*'
    r'(?=(?:\d|(?:сегодня|завтра|послезавтра|понедельник\w*|вторник\w*|сред\w*|'
    r'четверг\w*|пятниц\w*|суббот\w*|воскресень\w*|пн|вт|ср|чт|пт|сб|вс|вечер\w*|'
    r'обед\w*|утр\w*|конц\w*|следующ\w*|встреч\w*|час\w*|'
    rf'{_SPOKEN_HOURS})\b)))', re.I,
)
_NEXT_MEETING = re.compile(r'(?:(?:до|к)\s+)?(?:следующ\w+\s+)?встреч[еи]', re.I)
_DATE_FORMATS = ('%Y-%m-%d', '%d.%m.%Y', '%d.%m')
_MONTHS = ('января февраля марта апреля мая июня июля августа сентября октября ноября декабря').split()
_SHORT_DAYS = dict(zip(('пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс'),
                       ('понедельник', 'вторник', 'среду', 'четверг', 'пятницу', 'субботу', 'воскресенье')))
_NICKNAMES = {
    'дмитрий': ('дима', 'диме', 'диму', 'дмитрия'),
    'анна': ('аня', 'ане', 'аню', 'анну'),
    'алексей': ('леша', 'леше', 'лешу', 'алексея'),
    'екатерина': ('катя', 'кате', 'катю', 'екатерину'),
    'ольга': ('оля', 'оле', 'олю', 'ольгу'),
    'сергей': ('сережа', 'сереже', 'сережу', 'сергея'),
    'мария': ('маша', 'маше', 'машу', 'марию'),
    'павел': ('павлу', 'павла', 'паша', 'паше', 'пашу'),
    'наталья': ('наташа', 'наташе', 'наташу', 'наталью'),
    'виктор': ('витя', 'вите', 'витю', 'виктора'),
    'игорь': ('игорю', 'игоря'),
}
_FORMS = (('ия', 'ии', 'ию'), ('ья', 'ье'), ('а', 'е', 'у'), ('й', 'ю'),
          ('ов', 'ову', 'ова'), ('ев', 'еву', 'ева'), ('ин', 'ину', 'ина'))


class Clarify(ValueError):
    def __init__(self, question: str, span: tuple[int, int], *, prefix: str = '', day: date | None = None) -> None:
        super().__init__(question)
        self.span, self.prefix, self.day = span, prefix, day

    def apply(self, original: str, answer: str) -> str:
        start, end = self.span
        answer = answer.strip().rstrip('.!?')
        if self.day and not _DATE.search(answer) and _CLOCK.search(answer):
            answer = f'{self.day.isoformat()} {answer}'
        return f'{original[:start]}{self.prefix}{answer}{original[end:]}'



@dataclass(frozen=True)
class Instruction:
    person: Person
    text: str
    due: datetime | None


@dataclass(frozen=True)
class Request:
    tasks: tuple[Instruction, ...]
    day: date
    at: time | None
    meeting_span: tuple[int, int]


def _forms(word: str) -> set[str]:
    forms = {word, *_NICKNAMES.get(word, ())}
    for suffix, *variants in _FORMS:
        if word.endswith(suffix):
            forms.update(word[:-len(suffix)] + variant for variant in variants)
            break
    else:
        forms.update((word + 'у', word + 'а'))
    return forms


def names(organization: Organization, leader_id: str) -> dict[str, list[Person]]:
    result: dict[str, list[Person]] = {}
    for person in organization.people:
        if person.id == leader_id:
            continue
        first, *rest = normalize(person.name).split()
        first_forms = _forms(first)
        aliases = {normalize(person.name), person.id, *first_forms}
        if rest:
            last_forms = _forms(rest[-1])
            aliases.update(last_forms)
            aliases.update(f'{a} {b}' for a in first_forms for b in last_forms)
        for alias in aliases:
            result.setdefault(alias, []).append(person)
    return result


def _date(token: str, today: date) -> date | None:
    token = normalize(token)
    if token == 'воскресенья':
        token = 'воскресенье'
    if day := relative_day(_SHORT_DAYS.get(token, token), today):
        return day
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(token, fmt).date() if fmt != '%d.%m' else (
                datetime.strptime(f'{token}.{today.year}', '%d.%m.%Y').date()
            )
        except ValueError:
            continue
    parts = token.split()
    if len(parts) > 1 and parts[1] in _MONTHS:
        try:
            return date(int(parts[2]) if len(parts) == 3 else today.year,
                        _MONTHS.index(parts[1]) + 1, int(parts[0]))
        except ValueError:
            pass
    return None


def _time(token: str) -> time | None:
    token = normalize(token)
    try:
        if ':' in token:
            return time(*map(int, token.split(':')))
        _, hour, *period = token.split()
        value = int(hour) if hour.isdigit() else _HOURS.index(hour)
        if period and period[0] in ('дня', 'вечера') and value < 12:
            value += 12
        return time(value)
    except ValueError:
        return None


def _schedule(text: str, span: tuple[int, int], now: datetime, *, meeting: bool) -> tuple[date, time | None]:
    # The command and task deadline both use the leader's calendar time zone.
    dates, times = list(_DATE.finditer(text)), list(_CLOCK.finditer(text))
    days = {_date(match[0], now.date()) for match in dates}
    clocks = {_time(match[0].strip()) for match in times}
    if dates and not times and (hour := re.match(r'\s+(\d{1,2})\b(?![.:-])', text[dates[-1].end():])):
        clocks.add(_time('в ' + hour[1]))
    label = 'следующей встречи' if meeting else 'поручения'
    if _VAGUE.search(text) or len(days) > 1 or len(clocks) > 1 or None in days | clocks:
        raise Clarify(f'Уточните дату и время {label}.', span, day=next(iter(days)) if len(days) == 1 else None)
    at = next(iter(clocks), None)
    day = next(iter(days), None)
    if day is None and not meeting and at is not None:
        day = now.date()
    if day is None:
        raise Clarify(f'На какую дату назначить встречу?' if meeting else 'К какой дате нужен результат?', span)
    if day < now.date() or (day == now.date() and at is not None and at <= now.time()):
        raise Clarify(f'Укажите будущие дату и время {label}.', span)
    return day, at


def _parts(text: str, start: int, stop: int):
    for boundary in _SENTENCE.finditer(text, start, stop):
        yield start, boundary.start()
        start = boundary.end()
    yield start, stop


def parse(text: str, organization: Organization, leader_id: str, now: datetime) -> Request:
    if not text.strip() or len(text) > 3500:
        raise ValueError('Отправьте поручения и дату встречи в сообщении до 3500 символов.')
    aliases = names(organization, leader_id)
    options = '|'.join(re.escape(alias).replace('е', '[её]') for alias in sorted(aliases, key=len, reverse=True))
    known = re.compile(
        rf'(?<![\w-])(?P<name>{options})(?![\w-])'
        rf'(?:\s*[-—–:,]\s*|\s+(?={_ACTION}))', re.I,
    ) if options else re.compile(r'(?!)')
    bare = re.compile(
        rf'^\s*(?:{_LEAD})?(?:пусть\s+)?(?P<name>{_SELECTOR}?)'
        rf'(?:\s+с\s+\S+)?{_LINK}(?={_ACTION}|[-—–:])', re.I,
    )
    tagged = re.compile(rf'^\s*(?:{_LEAD})?(?P<name>{_SELECTOR})\s*[-—–:]\s*', re.I)
    inline_tagged = re.compile(
        rf'(?:(?:,|\bи\b|\bа\b)\s+)(?:{_LEAD})?(?P<name>{_SELECTOR})\s*[-—–:]\s*', re.I,
    )
    inline_dative = re.compile(
        rf'(?:,\s*|\bи\s+|\bа\s+)(?:{_LEAD})?'
        rf'(?P<name>{_NAME}(?<!-)(?:у|ю|е|и)(?: {_NAME}(?:у|ю|е|и))?)\s+(?={_ACTION})', re.I,
    )
    implied_due = re.compile(rf'\s+(?:{_DATE.pattern})(?:\s+(?:{_CLOCK.pattern}|вечером|утром))?$', re.I)

    meetings = list(_MEETING.finditer(text))
    if len(meetings) > 1:
        raise ValueError('Назовите одну дату следующей встречи и повторите поручения.')
    tasks = []
    sections = [(0, len(text))]
    schedule = None
    if meetings:
        meeting = meetings[0]
        end = next((b.start() for b in _SENTENCE.finditer(text, meeting.end())), len(text))
        # "В понедельник встреча" and "следующая встреча в понедельник" are both accepted.
        start, end = meeting.start(), end
        date_before = re.search(rf'\b(?:в|на)\s+({_DATE.pattern})\s*[, ]*$', text[:start], re.I)
        if date_before:
            start = date_before.start()
        raw = text[start:end]
        if named := known.search(text, meeting.end(), end):
            end = named.start()
            raw = text[start:end]
        schedule = (start, end, raw)
        sections = [(0, start), (end, len(text))]

    for section in sections:
        for start, end in _parts(text, *section):
            piece = text[start:end]
            matches = list(known.finditer(piece))
            first = tagged.match(piece) or (bare.match(piece) if not matches else None)
            if first and not any(match.start('name') == first.start('name') for match in matches):
                matches.append(first)
            for pattern in (inline_tagged, inline_dative):
                for match in pattern.finditer(piece):
                    if not any(match.start('name') <= prior.start('name') < match.end() for prior in matches):
                        matches.append(match)
            matches.sort(key=lambda match: match.start('name'))
            for i, match in enumerate(matches):
                a, b = (start + index for index in match.span('name'))
                candidates = aliases.get(normalize(match['name']), ())
                if len(candidates) != 1:
                    labels = ' или '.join(person.name for person in candidates)
                    question = (f'Кого вы имели в виду — {labels}?' if labels else
                                f'Кого из оргструктуры вы назвали «{text[a:b]}»?')
                    raise Clarify(question, (a, b))
                limit = matches[i + 1].start() if i + 1 < len(matches) else len(piece)
                action = re.sub(r'(?:[, ]+|\s+и\s+)(?:(?:и|а)\s*)?(?:(?:поручи|попроси|передай)\s*)?$', '',
                                piece[match.end():limit].strip()).rstrip(' ,.!?—–:')
                action = re.sub(r'\s*,?\s+(?:он|она)\s+(?:в\s+\S+\s+)?(?:разбирается|знает)\b.*$', '',
                                action, flags=re.I)
                if not action or len(action) > 300:
                    raise Clarify(f'Что именно поручить сотруднику {candidates[0].name}?',
                                  (start + match.end(), start + limit), prefix=' ')
                due = None
                tail = _DUE.search(action) or implied_due.search(action)
                if tail:
                    raw_due = action[tail.start():].strip()
                    span = start + match.end() + len(piece[match.end():limit]) - len(piece[match.end():limit].lstrip())
                    if not _NEXT_MEETING.fullmatch(raw_due):
                        where = (span + tail.start(), span + len(action))
                        try:
                            due_day, due_at = _schedule(raw_due, where, now, meeting=False)
                        except Clarify as exc:
                            raise Clarify(str(exc), where, prefix=' к ', day=exc.day) from exc
                        due = datetime.combine(due_day, due_at or time(18), now.tzinfo)
                        if due <= now:
                            raise Clarify('К какому будущему времени нужен результат?',
                                          (span + tail.start(), span + len(action)), prefix=' к ')
                    action = action[:tail.start()].rstrip(' ,')
                tasks.append(Instruction(candidates[0], action, due))
    if not tasks:
        raise ValueError('Назовите исполнителя и задачу. Например, «Дмитрию — сравнить модели».')
    if len(tasks) > 8:
        raise ValueError('В одной карточке можно подтвердить до восьми поручений.')
    if not schedule:
        separator = ' ' if text.rstrip().endswith(('.', '!', '?')) else '. '
        raise Clarify('На какой день назначить следующую встречу?', (len(text), len(text)),
                      prefix=separator + 'Следующая встреча ')
    start, end, raw = schedule
    try:
        day, at = _schedule(raw, (start, end), now, meeting=True)
    except Clarify as exc:
        raise Clarify(str(exc), exc.span, prefix='Следующая встреча ', day=exc.day) from exc
    return Request(tuple(tasks), day, at, (start, end))
