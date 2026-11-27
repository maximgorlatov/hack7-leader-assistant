from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .dates import relative_day
from .memory import BULLET, CHECKBOX, OPEN_SECTION, TASK_SECTION, Source, meeting_date
from .models import DATASET, normalize

PROTOCOLS = DATASET.parent / 'protocols'
_MONTHS = 'января февраля марта апреля мая июня июля августа сентября октября ноября декабря'.split()
_MONTH_PATTERN = '|'.join(_MONTHS)
_DATE = re.compile(r'\b(?:\d{4}-\d\d-\d\d|\d\d?\.\d\d?\.\d{4})\b')
_HUMAN_DATE = re.compile(rf'\b(\d{{1,2}}) ({_MONTH_PATTERN})(?: (\d{{4}}))?\b')
_ACTION = re.compile(r'^\*{0,2}(?:задача|поручение)\s*:\*{0,2}\s*(.+)', re.I)
_FIELD = re.compile(r'(?:^|;\s*)\*{0,2}(исполнитель|ответственный|срок)\s*:\*{0,2}\s*([^;]+)', re.I)
_OWNER_PREFIX = re.compile(r'^([^:;]{1,65}?)\s*:\s+(.+)')
_NAME = r'[А-ЯЁ][а-яё-]+'
_PROMISE = re.compile(rf'^({_NAME}(?: {_NAME}){{1,2}}|p\d+)\s+(?:по)?обещал[аи]?\s+(.+)')
_PROMISE_DEADLINE = re.compile(
    rf'\s+(?:до|к|не позднее)\s+(?:\d{{4}}-\d\d-\d\d|\d{{1,2}}\.\d\d(?:\.\d{{4}})?|'
    rf'\d{{1,2}} (?:{_MONTH_PATTERN})(?: \d{{4}})?|конца месяца)[.!]?$',
    re.I,
)
_DATIVE = r'(?![А-ЯЁ][а-яё-]*ски\b)[А-ЯЁ][а-яё-]*(?:у|ю|е|и)'
_DATIVE_ACTION = re.compile(
    rf'^({_DATIVE}(?: {_DATIVE})?(?: и {_DATIVE}(?: {_DATIVE})?)?)\s+([а-яё-]+ть(?:ся)?\b.*)'
)
_NAMED_ACTION = re.compile(
    rf'^((?:Speaker \d+|{_NAME})(?: и {_NAME})?)\s+'
    r'((?:пришл[её]т|приступит|составит|займутся?|подготовит|предоставит)\b.*)'
)
_DUE_HINT = re.compile(
    r'\b(?:до конца месяца|к следующ\w+ (?:встрече|звонку)|'
    r'после (?:получения|согласования) [^.;]+|срок [^.;]+)\b', re.I,
)


@dataclass(frozen=True)
class Mention:
    title: str
    owner: str | None
    due: date | None
    due_note: str | None
    completed: bool
    source: Source

    @property
    def day(self) -> date | None:
        return date.fromisoformat(self.source.date) if self.source.date else None


@dataclass(frozen=True)
class Protocol:
    file: str
    title: str
    day: date | None
    mentions: tuple[Mention, ...]


def _due(text: str, explicit: str | None, day: date | None) -> tuple[date | None, str | None]:
    normalized = normalize(text)
    if explicit and day and (due := relative_day(normalize(explicit), day)):
        return due, explicit
    marker = re.search(r'\b(?:до|к|срок|не позднее)\s+(?=\d|конца месяца)', normalized)
    value = normalize(explicit) if explicit else normalized[marker.end():] if marker else normalized
    full_dates = _DATE.findall(value)
    day_month = re.findall(r'\b(\d{1,2})\.(\d{2})\b(?!\.\d)', value) if not full_dates else []
    human_dates = _HUMAN_DATE.findall(value)
    candidates = set()
    try:
        for token in full_dates:
            if '-' in token:
                candidates.add(date.fromisoformat(token))
            else:
                dd, mm, yyyy = map(int, token.split('.'))
                candidates.add(date(yyyy, mm, dd))
        for dd, mm in day_month:
            if day:
                candidates.add(date(day.year, int(mm), int(dd)))
        for dd, month, year in human_dates:
            if year or day:
                candidates.add(date(int(year or day.year), _MONTHS.index(month) + 1, int(dd)))
        if day and (value.startswith('конца месяца') or 'до конца месяца' in value):
            candidates.add(day.replace(day=calendar.monthrange(day.year, day.month)[1]))
    except ValueError:
        return None, explicit or text

    if len(candidates) == 1:
        # Inline dates record a deadline only when the wording says so.
        if explicit or marker:
            return candidates.pop(), explicit
    hint = _DUE_HINT.search(text)
    note = explicit or (hint[0] if hint else None)
    if note is None and (marker or len(candidates) > 1 or 'ориентировочно' in value):
        note = ' / '.join([*full_dates, *(f'{dd}.{mm}' for dd, mm in day_month),
                           *(' '.join(parts).strip() for parts in human_dates)])
    return None, note


def known_owner(owner: str | None) -> bool:
    return bool(owner and not re.fullmatch(r'(?:speaker|спикер)\s*\d+|—|не (?:указан|назначен)',
                                           normalize(owner)))


def _mention(line: str, section: str, source: Source, day: date | None) -> Mention | None:
    if OPEN_SECTION.search(section):
        return None
    bullet = BULLET.match(line)
    text = (bullet[1] if bullet else line).strip()
    check = CHECKBOX.match(text)
    promise = _PROMISE.match(check[2].strip() if check else text)
    if not bullet and not promise:
        return None
    if check:
        text = check[2].strip()
    elif action := _ACTION.match(text):
        text = action[1].strip()
    elif not promise and not TASK_SECTION.search(section):
        return None
    if not text or text.startswith('['):
        return None

    fields = {normalize(match[1]): match[2].strip() for match in _FIELD.finditer(text)}
    text = _FIELD.sub('', text).strip()
    owner = fields.get('исполнитель') or fields.get('ответственный')
    if not owner:
        prefix = _OWNER_PREFIX.match(text)
        if prefix and (prefix[1][0].isupper() or re.fullmatch(r'p\d+', prefix[1])):
            owner, text = prefix.groups()
        elif named := (_PROMISE.match(text) or _DATIVE_ACTION.match(text) or _NAMED_ACTION.match(text)):
            owner, text = named.groups()
    due, note = _due(text, fields.get('срок'), day)
    if promise and due:
        text = _PROMISE_DEADLINE.sub('', text)
    if not text:
        return None
    return Mention(text, owner.strip() if owner else None, due, note, bool(check and check[1] != ' '), source)


def parse_protocol(text: str, file: str, *, year: int | None = None,
                   meeting_day: date | None = None) -> Protocol:
    lines = text.splitlines()
    title_index = next((i for i, line in enumerate(lines) if line.strip()), -1)
    title = lines[title_index].lstrip('# ').strip() if title_index >= 0 else Path(file).stem
    iso_day = meeting_day.isoformat() if meeting_day else meeting_date(lines, Path(file).name, year)
    day = date.fromisoformat(iso_day) if iso_day else None
    section = ''
    ignored_level = None
    mentions = []
    for index, line in enumerate(lines):
        if index == title_index:
            continue
        if heading := re.match(r'^\s*(#+)\s+(.+)', line):
            level = len(heading[1])
            section = normalize(heading[2].strip(' *'))
            if ignored_level is not None and level <= ignored_level:
                ignored_level = None
            if OPEN_SECTION.search(section):
                ignored_level = level
            continue
        if ignored_level is None:
            source = Source(file, 'summary', title, iso_day, f'L{index + 1}', line.strip())
            if mention := _mention(line, section, source, day):
                mentions.append(mention)
    return Protocol(file, title, day, tuple(mentions))


def read_protocol(path: str | Path, *, year: int | None = None) -> Protocol:
    path = Path(path).resolve(strict=True)
    return parse_protocol(path.read_text(encoding='utf-8-sig'), str(path), year=year)


def read_protocols(root: Path, *, year: int | None = None) -> list[Protocol]:
    if not root.is_dir():
        raise FileNotFoundError(root)
    protocols = [read_protocol(path, year=year) for path in root.rglob('*.txt')
                 if path.name.casefold().endswith('-summary.txt')]
    return sorted(protocols, key=lambda protocol: (protocol.day or date.max, protocol.file))
