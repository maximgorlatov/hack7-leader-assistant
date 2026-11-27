from __future__ import annotations

import json
from pathlib import Path

import re
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from typing import TYPE_CHECKING

from .assignment_matching import keywords, match_text
from .mail_groups import mail_key
from .memory import Source
from .models import Email, Organization, normalize
from .profile import Profile
from .protocols import Protocol, known_owner
from .registry import Assignment
from .tasks import TaskRecord
from .triage import CUSTOMER, EXTERNAL, MANAGEMENT, MONEY, PEOPLE, Decision

if TYPE_CHECKING:
    from .morning import Event


def demo_reply(email_id: str) -> str:
    # Демо-съёмка с живым ящиком: заготовленные ответы Ивана на засеянные письма.
    path = Path('.runtime/seed_replies.json')
    if not path.is_file():
        return ''
    try:
        return str(json.loads(path.read_text(encoding='utf-8')).get(email_id) or '')
    except (OSError, ValueError):
        return ''


def demo_followup(email_id: str) -> dict:
    # Демо: после «Отправить» агент сам пишет ответственному в Телеграм то, что Иван обещал клиенту.
    path = Path('.runtime/seed_followups.json')
    if not path.is_file():
        return {}
    try:
        item = json.loads(path.read_text(encoding='utf-8')).get(email_id) or {}
    except (OSError, ValueError):
        return {}
    if not isinstance(item, dict) or not item.get('name') or not item.get('text'):
        return {}
    return {'name': str(item['name']), 'short': str(item.get('short') or item['name']), 'text': str(item['text'])}


def reply_draft(email: Email, decision: Decision) -> str:
    if text := demo_reply(email.id):
        return text
    if decision.draft:
        return decision.draft
    subject = ' '.join(email.subject.split())[:160]
    followup = {
        MONEY: 'Для решения нужно проверить обоснование и влияние на бюджет.',
        PEOPLE: 'По этому вопросу требуется отдельное кадровое решение.',
        CUSTOMER: 'Условия и сроки требуют внутреннего согласования.',
        MANAGEMENT: 'Уточню детали, чтобы дать точный ответ.',
        EXTERNAL: 'Для подтверждения нужно проверить условия и календарь.',
    }
    next_step = next((text for reason, text in followup.items() if decision.reason.startswith(reason)),
                     'Вопрос требует рассмотрения. Если есть дополнительные детали, пришлите их, пожалуйста.')
    return f'Здравствуйте! Спасибо за письмо по теме «{subject}». {next_step}'


def reply_key(email: Email, draft: str) -> str:
    return sha256('\0'.join((*mail_key(email), draft)).encode()).hexdigest()[:24]


@dataclass(frozen=True)
class Commitment:
    title: str
    due: date
    source: Source

    @property
    def promised(self) -> bool:
        return re.search(r'\b(?:по)?обещал[аи]?\b', normalize(self.source.fragment)) is not None

    def line(self) -> str:
        text = 'Вы обещали' if self.promised else 'За вами закреплено'
        return f'{text} «{self.title}» к {self.due:%d.%m.%Y} · {self.source.meeting}'


@dataclass(frozen=True)
class MeetingReminder:
    event: Event
    task_title: str
    owner: str
    due: date
    basis: str

    @property
    def key(self) -> str:
        fields = (self.event.start.isoformat(), self.event.title, self.task_title, self.owner, self.due.isoformat())
        return sha256('\0'.join(fields).encode()).hexdigest()[:24]

    def line(self) -> str:
        return (f'{self.event.start:%H:%M} · {self.event.title}. '
                f'{self.task_title} · срок {self.due:%d.%m} истёк. '
                f'Напомнить? Ответственный — {self.owner}. {self.basis}')


def commitments(today: date, profile: Profile, assignments: tuple[Assignment, ...],
                protocols: tuple[Protocol, ...], snapshot: tuple[TaskRecord, ...]) -> tuple[Commitment, ...]:
    leader = {normalize(profile.name), normalize(profile.id)}
    known = [item for item in assignments if normalize(item.owner or '') in leader]
    tracked = {match_text(item.title) for item in known}
    closed = {match_text(task.title) for task in snapshot if not task.active and normalize(task.owner) in leader}
    records = {}
    for protocol in sorted(protocols, key=lambda item: (item.day or date.max, item.file)):
        if protocol.day is None or protocol.day > today:
            continue
        for mention in protocol.mentions:
            key = match_text(mention.title)
            if normalize(mention.owner or '') in leader and key not in tracked:
                if mention.completed:
                    records.pop(key, None)
                elif mention.due:
                    records[key] = Commitment(mention.title, mention.due, mention.source)
    for item in known:
        due, _ = item.deadline
        sources = [mention.source for mention in item.mentions if mention.source.kind == 'summary']
        if item.active and due and sources:
            records[match_text(item.title)] = Commitment(item.title, due, sources[-1])
    return tuple(sorted(
        (item for key, item in records.items()
         if key not in closed and (item.due - today).days <= profile.reminder_days),
        key=lambda item: (item.due, item.title),
    ))


def _entities(title: str) -> set[str]:
    return {normalize(entity) for entity in re.findall(r'[«"]([^»"]+)[»"]', title)}


def meeting_reminders(today: date, events: tuple[Event, ...], snapshot: tuple[TaskRecord, ...],
                      assignments: tuple[Assignment, ...], organization: Organization) -> tuple[MeetingReminder, ...]:
    overdue = [(task.title, task.owner, task.due, ()) for task in snapshot
               if task.overdue_by_date(today) and known_owner(task.owner)]
    overdue.extend((task.title, task.owner, task.deadline[0],
                    tuple(mention.source.meeting for mention in task.mentions if mention.source.meeting))
                   for task in assignments if task.overdue(today) and known_owner(task.owner))
    results = {}
    timed = [event for event in events if not event.all_day]
    for title, owner, due, sources in overdue:
        person = organization.resolve(owner)
        name = person.name if person else owner
        identities = {normalize(name)}
        if person:
            identities.add(f'{person.id}@company.example'.casefold())
        topic_matches = []
        attendee_matches = []
        for event in timed:
            if (normalize(event.title) in map(normalize, sources)
                    or _entities(event.title) & _entities(title)
                    or len(keywords(event.title) & keywords(title)) >= 2):
                topic_matches.append(event)
            if identities.intersection(map(normalize, event.attendees)):
                attendee_matches.append(event)
        common = [event for event in topic_matches if event in attendee_matches]
        individual = [event for event in attendee_matches if set(map(normalize, event.attendees)) <= identities]
        matches = common or topic_matches or individual or attendee_matches
        if len(matches) == 1:
            basis = ('Есть общая тема в источниках.' if topic_matches else 'Участник встречи по календарю.')
            reminder = MeetingReminder(matches[0], title, name, due, basis)
            results[reminder.key] = reminder
    return tuple(sorted(results.values(), key=lambda item: (item.event.start, item.due, item.task_title)))
