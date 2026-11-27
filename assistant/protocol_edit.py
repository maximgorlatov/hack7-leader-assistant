from __future__ import annotations

import re
from datetime import datetime
from difflib import SequenceMatcher

from .profile import Profile

Rule = tuple[str, str, str]
EDIT = re.compile(r'^(?:было\s*[:—-]?\s+)?(.+?)\s*(?:=>|→|\.?\s+стало\s*[:—-]?\s+)\s*(.+)$', re.I)


def apply_rules(text: str, rules: list[Rule]) -> str:
    lines = {old: new for kind, old, new in rules if kind == 'line'}
    phrases = {old: new for kind, old, new in rules if kind == 'phrase'}
    pattern = re.compile('|'.join(map(re.escape, sorted(phrases, key=len, reverse=True)))) if phrases else None
    result = []
    for line in text.split('\n'):
        if line in lines:
            if lines[line]:
                result.append(lines[line])
        else:
            result.append(pattern.sub(lambda match: phrases[match[0]], line) if pattern else line)
    return '\n'.join(result)


def revised(text: str, edit: str) -> tuple[str, list[Rule]]:
    edit = edit.strip()
    if not edit or len(edit) > 100_000:
        raise ValueError('Введите правку до 100 000 символов.')
    match = EDIT.fullmatch(edit)
    if match:
        old, new = map(str.strip, match.groups())
        if edit.casefold().startswith('было') and '=>' not in edit and '→' not in edit:
            new = new.removesuffix('.')
        if not old or not new:
            raise ValueError('Укажите оба фрагмента правки.')
        if old not in text:
            alternate = old.rstrip('.')
            if alternate in text:
                old = alternate
            else:
                raise ValueError('Фрагмент «было» не найден. Скопируйте его из протокола.')
        rules = [('phrase', old, new)]
        result = apply_rules(text, rules)
    else:
        if '\n' not in edit:
            raise ValueError('Для замены используйте «было => стало». Полный протокол должен содержать несколько строк.')
        result = edit
        before, after = text.splitlines(), edit.splitlines()
        rules = []
        for tag, start, stop, new_start, new_stop in SequenceMatcher(a=before, b=after, autojunk=False).get_opcodes():
            if tag in ('replace', 'delete'):
                old_lines = before[start:stop]
                new_lines = after[new_start:new_stop]
                for index, line in enumerate(old_lines):
                    if line.strip():
                        replacement = new_lines[index] if index < len(new_lines) else ''
                        if index == len(old_lines) - 1 and len(new_lines) > len(old_lines):
                            replacement = '\n'.join(new_lines[index:])
                        rules.append(('line', line, replacement))
            if tag == 'insert':
                previous = before[start - 1] if start else before[0]
                additions = after[new_start:new_stop]
                replacement = [previous, *additions] if start else [*additions, previous]
                rules.append(('line', previous, '\n'.join(replacement)))
    if result == text or not rules:
        raise ValueError('В протоколе нет изменений.')
    return result, rules


def followups(text: str, profile: Profile) -> tuple[tuple[datetime, datetime, str], ...]:
    events = []
    for line in text.splitlines():
        if not line.strip().casefold().startswith('встреча:') or '|' not in line:
            continue
        try:
            start_raw, end_raw, title = (part.strip() for part in line.split(':', 1)[1].split('|', 2))
            dates = [datetime.fromisoformat(value) for value in (start_raw, end_raw)]
            start, end = (value if value.tzinfo else value.replace(tzinfo=profile.timezone) for value in dates)
            if not title or end <= start:
                raise ValueError
        except ValueError as exc:
            raise ValueError('Формат встречи — Встреча: ГГГГ-ММ-ДДT10:00 | ГГГГ-ММ-ДДT10:30 | Тема') from exc
        events.append((start, end, title))
    return tuple(events)
