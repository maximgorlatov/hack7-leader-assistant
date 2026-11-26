from __future__ import annotations

import csv
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median

import yaml

from .models import category_key, normalize
from .profile_store import atomic_write

_WORD = re.compile(r'[^\W\d_]+(?:-[^\W\d_]+)*', re.UNICODE)
_GREETING = re.compile(r'^(Здравствуйте|Добрый день|Доброе утро|Привет)(?=[ ,!\.]|$)', re.I)
_SIGNOFF = re.compile(r'^(С уважением|С наилучшими пожеланиями|Спасибо|Благодарю)[,.! ]*$', re.I)
_REQUEST = re.compile(r'(?:^|[.!?]\s+|,\s+)(прошу|нужно|давай|давайте|жду)\s+\w', re.I)
_PRONOUNS = {'ты': {'ты', 'тебе', 'тебя', 'твой', 'твою'}, 'вы': {'вы', 'вам', 'вас', 'ваш', 'вашу'}}


@dataclass(frozen=True)
class StyleProfile:
    sent_samples: int = 0
    protocol_samples: int = 0
    median_words: int | float | None = None
    address: str | None = None
    uses_name: bool | None = None
    greeting: str | None = None
    signature: str | None = None
    assignment_phrases: tuple[str, ...] = ()
    observed_mail: dict[str, dict[str, int]] = field(default_factory=dict)
    labelled_inbox: dict[str, dict[str, int]] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()

    def draft_reply(self, text: str, *, name: str = '', next_step: str = '', due: str = '') -> str:
        parts = []
        name = name.strip() if self.uses_name else ''
        if self.greeting:
            parts.append(f'{self.greeting}, {name}!' if name else f'{self.greeting}!')
        elif name:
            parts.append(f'{name},')
        parts.append(text.strip())
        if next_step.strip():
            parts.append(next_step.strip())
        if due.strip():
            parts.append(f'Срок — {due.strip()}.')
        if self.signature:
            parts.append(self.signature)
        return '\n'.join(part for part in parts if part)

    def draft_assignment(self, task: str, *, name: str = '', due: str = '') -> str:
        wording = next((phrase for phrase in self.assignment_phrases if phrase in ('Прошу', 'Нужно')), '')
        task = ' '.join(task.split()).rstrip('.')
        content = f'{wording} {task[:1].lower()}{task[1:]}' if wording else task
        if name and self.uses_name:
            content = f'{name}, {content[:1].lower()}{content[1:]}'
        parts = [f'{content}.']
        if due.strip():
            parts.append(f'Срок — {due.strip()}.')
        return ' '.join(parts)

    def reminder(self, name: str, task: str) -> str:
        if 'Прошу' in self.assignment_phrases or self.address == 'вы':
            return f'{name}, прошу сообщить статус и срок по «{task}».'
        return f'{name}, жду ответ по «{task}». Что по срокам?'


def _csv(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open(encoding='utf-8-sig', newline='') as source:
        return list(csv.DictReader(source))


def _common(values: list, minimum: int):
    ranked = Counter(value for value in values if value is not None).most_common(2)
    if ranked and ranked[0][1] >= minimum and ranked[0][1] > len(values) / 2:
        return ranked[0][0]
    return None


def _date(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def learn_style(dataset: Path, protocols: Path, leader_address: str, *,
                leader_labels: tuple[str, ...] = (), minimum: int = 3,
                quick_within: timedelta = timedelta(hours=4)) -> StyleProfile:
    """Learn from authored text and explicitly linked mail, retaining labels separately."""
    if not leader_address.strip() or minimum < 2 or quick_within <= timedelta(0):
        raise ValueError('Нужны адрес руководителя, минимум два примера и положительный интервал быстрого ответа.')
    inbox = _csv(dataset / 'inbox.csv')
    authored = [row for row in [*_csv(dataset / 'sent.csv'), *inbox]
                if row.get('from_email', '').strip().casefold() == leader_address.strip().casefold()
                and row.get('body', '').strip()]
    sent = list({row.get('id') or (row.get('to'), row['body'], row.get('sent_at')): row
                 for row in authored}.values())
    labels = {normalize(label) for label in leader_labels if label.strip()}
    turns = []
    if labels:
        for path in sorted(protocols.rglob('*-transcript.txt')):
            for line in path.read_text(encoding='utf-8-sig').splitlines():
                speaker, sep, text = line.partition(': ')
                if sep and normalize(speaker.strip()) in labels and text.strip():
                    turns.append(text.strip())

    greetings, signatures, addresses, uses_name = [], [], [], []
    for row in sent:
        lines = [line.strip() for line in row['body'].splitlines() if line.strip()]
        greeting = _GREETING.match(lines[0])
        greetings.append(greeting[1].capitalize() if greeting else None)
        signature = next((index for index in range(max(1, len(lines) - 4), len(lines))
                          if _SIGNOFF.fullmatch(lines[index])), None)
        signatures.append('\n'.join(lines[signature:]) if signature is not None else None)
        words = {normalize(word) for word in _WORD.findall(row['body'])}
        found = [mode for mode, vocabulary in _PRONOUNS.items() if words & vocabulary]
        addresses.append(found[0] if len(found) == 1 else None)
        if recipient := row.get('recipient_name', '').strip():
            uses_name.append(normalize(recipient.split()[0]) in {
                normalize(word) for word in _WORD.findall(lines[0])
            })

    phrases = Counter()
    for text in [*(row['body'] for row in sent), *turns]:
        phrases.update({match[1].capitalize() for match in _REQUEST.finditer(text)})
    reference: dict[str, Counter] = defaultdict(Counter)
    for row in inbox:
        if action := row.get('expected_action'):
            reference[category_key(row.get('category') or '')][action] += 1
    incoming = {row['id']: row for row in inbox if row.get('id')}
    observed: dict[str, Counter] = defaultdict(Counter)
    replies: dict[str, timedelta] = {}
    for row in sent:
        reply_id = row.get('in_reply_to')
        original = incoming.get(reply_id)
        if original is None:
            continue
        received, answered = _date(original.get('received')), _date(row.get('sent_at') or row.get('received'))
        if received is None or answered is None or bool(answered.tzinfo) != bool(received.tzinfo):
            continue
        elapsed = answered - received
        if elapsed >= timedelta(0):
            replies[reply_id] = min(elapsed, replies.get(reply_id, elapsed))
    for reply_id, elapsed in replies.items():
        key = category_key(incoming[reply_id].get('category') or '')
        observed[key]['answered'] += 1
        if elapsed <= quick_within:
            observed[key]['quick'] += 1
    ignored = {
        row.get('email_id') for row in _csv(dataset / 'mail_observations.csv')
        if row.get('outcome') == 'ignored' and row.get('email_id') in incoming
    } - replies.keys()
    for email_id in ignored:
        observed[category_key(incoming[email_id].get('category') or '')]['ignored'] += 1

    warnings = []
    if len(sent) < minimum:
        warnings.append('Мало исходящих писем руководителя для вывода о длине, обращении и подписи.')
    if len(turns) < minimum:
        warnings.append('Мало реплик с подтверждённым авторством руководителя для вывода о его поручениях.')
    if len(replies) < minimum:
        warnings.append('Мало связанных по ID ответов с отметками времени для вывода о скорости ответа.')
    if len(ignored) < minimum:
        warnings.append('Мало наблюдений о явно проигнорированных письмах для вывода о поведении.')
    return StyleProfile(
        sent_samples=len(sent), protocol_samples=len(turns),
        median_words=median(len(_WORD.findall(row['body'])) for row in sent) if len(sent) >= minimum else None,
        address=_common(addresses, minimum), uses_name=_common(uses_name, minimum),
        greeting=_common(greetings, minimum), signature=_common(signatures, minimum),
        assignment_phrases=tuple(phrase for phrase, count in phrases.most_common() if count >= minimum),
        observed_mail={key: dict(counts) for key, counts in sorted(observed.items())},
        labelled_inbox={key: dict(counts) for key, counts in sorted(reference.items())},
        warnings=tuple(warnings),
    )


def load_style(path: Path) -> StyleProfile:
    if not path.is_file():
        return StyleProfile(warnings=('Профиль стиля ещё не собран.',))
    data = yaml.safe_load(path.read_text(encoding='utf-8-sig'))
    return StyleProfile(**{
        **data, 'assignment_phrases': tuple(data['assignment_phrases']), 'warnings': tuple(data['warnings']),
    })


def save_style(path: Path, profile: StyleProfile) -> None:
    atomic_write(path, yaml.safe_dump(asdict(profile), allow_unicode=True, sort_keys=False).encode())
