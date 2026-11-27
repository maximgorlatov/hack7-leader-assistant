from __future__ import annotations

import argparse
import sqlite3
from datetime import date
from pathlib import Path

from .dates import moscow_today
from .embeddings import EmbeddingError, HashEmbeddings, LocalEmbeddings
from .models import DEFAULT_PROFILE
from .profile import load_profile
from .protocols import PROTOCOLS, Protocol, read_protocol, read_protocols
from .registry import Assignment, Notice, Registry


def protocol_lines(protocol: Protocol) -> list[str]:
    lines = [f'{protocol.day or "Дата не указана"} · {protocol.title} · поручений: {len(protocol.mentions)}']
    for item in protocol.mentions:
        state = ' · выполнено' if item.completed else ''
        lines.append(f'{item.source.locator} · {item.title} · '
                     f'{item.owner or "исполнитель не указан"} · срок {item.due or item.due_note or "не указан"}{state}')
    return lines


def assignment_lines(task: Assignment) -> list[str]:
    due, note = task.deadline
    state = 'в работе' if task.active else f'закрыто {task.closed_on or "(дата неизвестна)"}'
    lines = [f'{task.id} · {task.title} · {task.owner or "исполнитель не указан"} · '
             f'срок {due or note or "не указан"} · {state} · встреч {task.meeting_count}']
    sources = {item.source for item in task.mentions}
    for source in sorted(sources, key=lambda item: (item.date or '', item.file, int(item.locator[1:]))):
        lines.append(f'  {source.date or "без даты"} · {source.meeting} · {source.file}:{source.locator}')
    return lines


def notice_lines(notices: tuple[Notice, ...]) -> list[str]:
    return [f'{notice.recipient} · {notice.message}' for notice in notices]


def scan_lines(registry: Registry, protocols: list[Protocol]) -> list[str]:
    assignments = {task.id: task for task in registry.assignments()}
    repeat = [task for task in assignments.values() if task.meeting_count > 1]
    mentions = sum(len(protocol.mentions) for protocol in protocols)
    lines = [f'Протоколов: {len(protocols)} · упоминаний: {mentions} · поручений: {len(assignments)}',
             f'Повторно всплывающие поручения: {len(repeat)}']
    for task in repeat:
        lines.extend(assignment_lines(task))
    reviews = registry.reviews()
    lines.append(f'Возможные совпадения для проверки: {len(reviews)}')
    for review in reviews:
        task = assignments[review.task_id]
        candidate = assignments[review.candidate_id]
        current = next(item for item in task.mentions
                       if item.source.file == review.file and item.source.locator == review.locator)
        prior = next(item for item in candidate.mentions if item.source.file == review.candidate_file
                     and item.source.locator == review.candidate_locator)
        source, earlier = current.source, prior.source
        lines.extend([
            f'  {review.score:.2f} · {current.title} ↔ {prior.title}',
            f'    {source.date} · {source.meeting} · {source.locator} ({task.id})',
            f'    {earlier.date} · {earlier.meeting} · {earlier.locator} ({candidate.id})',
        ])
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description='Утверждение протоколов и реестр поручений')
    parser.add_argument('--db', type=Path, default=Path('assistant.sqlite3'))
    parser.add_argument('--profile', type=Path, default=DEFAULT_PROFILE)
    parser.add_argument('--embeddings', choices=('hash', 'local'), default='hash')
    parser.add_argument('--year', type=int, default=2026, help='Год для имён протоколов вида ММ-ДД')
    commands = parser.add_subparsers(dest='command', required=True)
    scan = commands.add_parser('scan', help='Проверить протоколы без записи в постоянный реестр')
    scan.add_argument('--protocols', type=Path, default=PROTOCOLS)
    for command in ('preview', 'approve', 'dispatch'):
        sub = commands.add_parser(command)
        sub.add_argument('protocol', type=Path)
        if command == 'approve':
            sub.add_argument('--link', action='append', default=[], metavar='L42=ASSIGNMENT_ID')
        if command == 'dispatch':
            sub.add_argument('--today', type=date.fromisoformat, default=moscow_today())
    for command in ('list', 'remind', 'close'):
        sub = commands.add_parser(command)
        sub.add_argument('--today', type=date.fromisoformat, default=moscow_today())
        if command == 'close':
            sub.add_argument('task_id')
    commands.add_parser('outbox')
    args = parser.parse_args()
    try:
        if args.command == 'preview':
            print('\n'.join(protocol_lines(read_protocol(args.protocol, year=args.year))))
            return 0
        embeddings = LocalEmbeddings() if args.embeddings == 'local' else HashEmbeddings()
        database = ':memory:' if args.command == 'scan' else args.db
        with Registry(database, load_profile(args.profile), embeddings) as registry:
            if args.command == 'scan':
                protocols = read_protocols(args.protocols, year=args.year)
                for protocol in protocols:
                    registry.approve(protocol)
                lines = scan_lines(registry, protocols)
            elif args.command == 'approve':
                if any('=' not in link for link in args.link):
                    parser.error('--link ожидает L42=ASSIGNMENT_ID')
                links = dict(link.split('=', 1) for link in args.link)
                protocol = read_protocol(args.protocol, year=args.year)
                ids = registry.approve(protocol, links=links)
                lines = [f'Утверждён «{protocol.title}» · {len(ids)} поручений', *ids]
            elif args.command == 'list':
                lines = [line for task in registry.assignments(args.today) for line in assignment_lines(task)]
            elif args.command == 'close':
                registry.close(args.task_id, args.today)
                lines = [f'Поручение {args.task_id} закрыто на {args.today}.']
            elif args.command == 'dispatch':
                lines = notice_lines(registry.dispatch(str(args.protocol.resolve()), args.today))
            elif args.command == 'remind':
                lines = notice_lines(registry.remind(args.today))
            else:
                lines = notice_lines(registry.outbox())
    except (OSError, ValueError, sqlite3.Error, EmbeddingError) as exc:
        parser.error(str(exc))
    print('\n'.join(lines or ['Нет записей.']))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
