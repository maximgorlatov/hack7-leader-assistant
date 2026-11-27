from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from datetime import date
from pathlib import Path

from .embeddings import HashEmbeddings
from .dates import moscow_today
from .demo_data import DemoData
from .models import DATASET, DEFAULT_PROFILE, Action, Email, Organization, normalize
from .morning import pending_mail
from .profile import Profile, load_profile
from .protocols import PROTOCOLS, read_protocols
from .registry import Assignment, Registry
from .tasks import TaskRecord, overdue_by_date, owned_open
from .triage import Decision, Triage



def ru_number(value: float, spec: str = 'g') -> str:
    return format(value, spec).replace('.', ',')


def closure_stats(assignments: tuple[Assignment, ...]) -> dict:
    closed = [task for task in assignments if not task.active]
    first = sum(task.meeting_count == 1 for task in closed)
    return {
        'tasks': len(assignments),
        'recurring_tasks': sum(task.meeting_count > 1 for task in assignments),
        'closed': len(closed),
        'closed_first': first,
        'percent': round(100 * first / len(closed), 2) if closed else None,
    }


def morning_topics(emails: list[Email]) -> int:
    return len({
        (normalize(mail.from_email), normalize(mail.to), normalize(mail.category),
         normalize(mail.subject), normalize(mail.body))
        for mail in emails
    })


def build_metrics(profile: Profile, today: date, triaged: list[tuple[Email, Decision]],
                  snapshot: tuple[TaskRecord, ...], before: tuple[Assignment, ...],
                  after: tuple[Assignment, ...] | None, *, closure_source: str) -> dict:
    active = [task for task in snapshot if task.active]
    owned = owned_open(snapshot, profile.name)
    overdue = [task for task in overdue_by_date(snapshot, today) if task not in owned]
    actions = Counter(decision.action for _, decision in triaged)
    morning_asks = pending_mail([email for email, decision in triaged if decision.action == Action.ASK],
                                today, profile, set())
    topics = morning_topics(morning_asks)
    return {
        'schema_version': 1,
        'profile_id': profile.id,
        'morning_date': today.isoformat(),
        'morning_at': profile.morning_at.strftime('%H:%M'),
        'timezone': str(profile.timezone),
        'unread_mail': {
            'before': len(triaged),
            'after': actions[Action.ASK],
            'actions': {action.value: actions[action] for action in Action},
            'basis': 'Сценарий разбора inbox.csv. Все входные письма считаются непрочитанными. '
                     'После обработки остаются письма, по которым нужно решение руководителя.',
        },
        'morning_open_questions': {
            'before': len(active),
            'after': len(owned) + len(overdue),
            'goal': {'min': 3, 'max': 4},
            'leader_owned_ids': [task.id for task in owned],
            'team_overdue_ids': [task.id for task in overdue],
            'mail_decision_messages': len(morning_asks),
            'mail_decision_topics': topics,
            'with_mail_topics': len(owned) + len(overdue) + topics,
            'basis': 'Срез tasks.csv. До — все открытые задачи команды. После — задачи руководителя '
                     'и просроченные по дате задачи команды. Решения по письмам подсчитаны отдельно.',
        },
        'first_meeting_closure': {
            'before': closure_stats(before),
            'after': closure_stats(after) if after is not None else None,
            'basis': closure_source,
        },
    }


def render_metrics(metrics: dict) -> str:
    mail = metrics['unread_mail']
    morning = metrics['morning_open_questions']
    closure = metrics['first_meeting_closure']

    def rate(stats: dict | None) -> str:
        if stats is None:
            return 'нет среза'
        if stats['percent'] is None:
            return f'нет данных ({stats["closed"]} закрыто)'
        return f'{stats["percent"]:g}% ({stats["closed_first"]}/{stats["closed"]})'

    rows = [
        ('Метрика', 'До', 'После'),
        ('Непрочитанные письма', str(mail['before']), str(mail['after'])),
        ('Открытые задачи в утреннем плане', str(morning['before']), str(morning['after'])),
        ('Закрыто с первой встречи', rate(closure['before']), rate(closure['after'])),
    ]
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    return '\n'.join([
        *('  '.join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
          for row in rows),
        '',
        f'Почта на {metrics["morning_at"]} · {morning["mail_decision_topics"]} отдельных тем '
        f'для решения ({morning["mail_decision_messages"]} писем).',
        'Цель 3–4 относится к очереди задач из tasks.csv. '
        f'С учётом тем из почты в очереди {morning["with_mail_topics"]} пунктов.',
        closure['basis'],
    ])


def write_json(path: Path, metrics: dict) -> None:
    path.write_text(json.dumps(metrics, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def main() -> int:
    parser = argparse.ArgumentParser(description='Таблица метрик на данных заказчика и JSON для панели')
    parser.add_argument('--dataset', type=Path, default=DATASET)
    parser.add_argument('--protocols', type=Path, default=PROTOCOLS)
    parser.add_argument('--profile', type=Path, default=DEFAULT_PROFILE)
    parser.add_argument('--today', type=date.fromisoformat, default=moscow_today())
    parser.add_argument('--protocol-year', type=int, default=2026)
    parser.add_argument('--registry', type=Path, help='SQLite-реестр для сравнения двух срезов')
    parser.add_argument('--before-date', type=date.fromisoformat, help='Дата исходного среза реестра')
    parser.add_argument('--json', type=Path)
    args = parser.parse_args()
    if bool(args.registry) != bool(args.before_date):
        parser.error('--registry и --before-date используются вместе')
    if args.before_date and args.before_date >= args.today:
        parser.error('--before-date должна быть раньше --today')
    try:
        profile = load_profile(args.profile)
        organization = Organization.load(args.dataset / 'org_structure.csv')
        triage = Triage(profile, organization)
        data = DemoData(args.dataset, args.today)
        decisions = [(email, triage.classify(email)) for email in data.inbox()]
        tasks = data.tasks()
        if args.registry:
            if not args.registry.is_file():
                parser.error(f'Реестр не найден: {args.registry}')
            with Registry(args.registry, profile, HashEmbeddings()) as registry:
                before = registry.assignments(args.before_date)
                after = registry.assignments(args.today)
            source = f'Реестр утверждённых поручений · срезы на {args.before_date} и {args.today}.'
        else:
            with Registry(':memory:', profile, HashEmbeddings()) as registry:
                for protocol in read_protocols(args.protocols, year=args.protocol_year):
                    registry.approve(protocol)
                before = registry.assignments(args.today)
            after = None
            source = ('Протоколы заказчика · доля измеряется по явным закрытиям. '
                      'Выгрузка не содержит истории после внедрения.')
        metrics = build_metrics(profile, args.today, decisions, tasks, before, after, closure_source=source)
        if args.json:
            write_json(args.json, metrics)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(render_metrics(metrics))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
