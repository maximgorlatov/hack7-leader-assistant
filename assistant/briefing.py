from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from .models import normalize
from .morning import day_label
from .protocols import read_protocols


@dataclass(frozen=True)
class Briefing:
    employee: str
    tasks: tuple[tuple[str, date | None], ...]
    promises: tuple[tuple[str, str], ...]
    mail: tuple[tuple[str, date], ...]
    today: date


def make_briefing(service, registry, selector: str, emails) -> Briefing:
    today = service.today()
    org = service.organization()
    person = org.resolve(selector) or org.resolve(selector.partition('@')[0])
    name = person.name if person else selector
    if not name.strip():
        raise ValueError('Укажите имя, ID или email сотрудника.')
    aliases = {normalize(name), normalize(selector)}
    if person:
        aliases.update((normalize(person.id), f'{person.id}@company.example'))
        first = name.split()[0]
        if sum(normalize(item.name.split()[0]) == normalize(first) for item in org.people) == 1:
            aliases.add(normalize(first))
    tasks = {}
    mentions = []
    registry_tasks = registry.assignments(today)
    for task in registry_tasks:
        if normalize(task.owner or '') in aliases:
            tasks[normalize(task.title)] = (task.title, task.deadline[0], task.active)
        mentions.extend(mention for mention in task.mentions
                        if mention.source.file.startswith(('telegram/protocol-', 'meeting/')))
    for task in service.dataset_view().tasks():
        if normalize(task.owner) in aliases:
            tasks.setdefault(normalize(task.title), (task.title, task.due, task.active))

    archive = service._protocol_archive()
    if archive.is_dir():
        for protocol in read_protocols(archive):
            if protocol.day is not None and protocol.day <= today:
                mentions.extend(protocol.mentions)
    promises = {}
    for mention in sorted(mentions, key=lambda item: item.source.date or ''):
        if normalize(mention.owner or '') in aliases and not mention.completed:
            key = normalize(mention.title)
            promises.pop(key, None)
            promises[key] = (mention.title, mention.source.meeting)
    ordered = sorted(((title, due) for title, due, active in tasks.values() if active),
                     key=lambda item: (item[1] or date.max, item[0]))
    mail = {}
    for email in sorted(emails, key=lambda item: item.received.replace(
            tzinfo=item.received.tzinfo or service.profile.timezone), reverse=True):
        if {normalize(email.from_email), normalize(email.from_name)} & aliases:
            received = email.received.replace(tzinfo=email.received.tzinfo or service.profile.timezone)
            received = received.astimezone(service.profile.timezone)
            if received <= service.clock():
                mail.setdefault((normalize(email.subject), normalize(email.body)), (email.subject, received.date()))
    return Briefing(name, tuple(ordered), tuple(reversed(tuple(promises.values())))[:4],
                    tuple(mail.values())[:3], today)


def briefing_text(brief: Briefing) -> str:
    rows = [f'Сводка к 1:1 · {brief.employee}', '', 'Открытые поручения']
    for title, due in brief.tasks[:8]:
        status = '⚠️ Просрочено' if due and due < brief.today else 'Сегодня' if due == brief.today else 'В срок'
        rows.append(f'• {status if due else "Без срока"} · {title}' + (f' · {day_label(due)}' if due else ''))
    if not brief.tasks:
        rows.append('• Открытых поручений нет.')
    rows.extend(('', 'Договорённости прошлых встреч'))
    rows.extend((f'• {title} · {source}' for title, source in brief.promises) if brief.promises else ('• Записей нет.',))
    rows.extend(('', 'Последние письма'))
    rows.extend((f'• {day_label(day)} · {subject}' for subject, day in brief.mail) if brief.mail else ('• Писем нет.',))
    question = (f'Какой статус «{brief.tasks[0][0]}» и что мешает завершению?' if brief.tasks else
                f'Как продвинулась договорённость «{brief.promises[0][0]}»?' if brief.promises else
                f'Какой следующий шаг по письму «{brief.mail[0][0]}»?' if brief.mail else
                'Какие приоритеты и препятствия обсудим?')
    rows.extend(('', f'Спросить · {question}'))
    return '\n'.join(rows)
