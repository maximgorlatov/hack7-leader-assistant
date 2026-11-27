from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

from .assignments import notice_lines, protocol_lines
from .authority import format_rub
from .embeddings import HashEmbeddings
from .dates import moscow_today
from .demo_data import DemoData
from .metrics import build_metrics, morning_topics, render_metrics, write_json
from .models import DATASET, DEFAULT_PROFILE, Action, Email, Organization
from .morning import MONTHS, build_plan, pending_mail
from .profile import Profile, load_profile
from .protocols import parse_protocol
from .registry import Registry
from .triage import Triage


def run_day(dataset: Path, profile: Profile, today: date) -> tuple[str, dict]:
    yesterday = today - timedelta(days=1)
    earlier = today - timedelta(days=4)
    data = DemoData(dataset, today)
    recurring = f'Обновить прогноз {MONTHS[today.month - 1]}'
    repeated_closed = 'Сверить сегментацию базы SMB'
    first_closed = 'Подготовить краткий отчёт по рискам'
    triage = Triage(profile, Organization.load(dataset / 'org_structure.csv'))
    history = (
        parse_protocol(f"""Сверка прогнозов
Дата: {earlier}
## Поручения
- [ ] Алексей Новиков: {recurring}; срок: {yesterday}
- [ ] Алексей Новиков: {repeated_closed}
""", 'demo/forecast-first.txt'),
        parse_protocol(f"""Повторная сверка прогнозов
Дата: {yesterday}
## Поручения
- [ ] Алексей Новиков: {recurring}
- [x] Алексей Новиков: {repeated_closed}
""", 'demo/forecast-followup.txt'),
    )
    inbox = pending_mail(data.inbox(), today, profile, set())
    staged = [(email, triage.classify(email)) for email in inbox]
    lines = [f'ДЕНЬ РУКОВОДИТЕЛЯ · {profile.name} · {today:%d.%m.%Y}',
             'Почта и календарь из набора заказчика. Протокол рабочего дня, расход и закрытия смоделированы.']
    with Registry(':memory:', profile, HashEmbeddings()) as registry:
        for protocol in history:
            registry.approve(protocol)
        before = registry.assignments(today)
        tasks = data.tasks()
        plan = build_plan(today, profile, None, tasks, staged, assignments=before,
                          extra_events=data.calendar(profile.timezone))
        lines.extend([
            '',
            f'{profile.morning_at:%H:%M} · Утренний план ({profile.channels.get("decisions", "Telegram")}, демо)',
            f'  Встречи: {len(plan.meetings)}. Защищённые блоки: {len(plan.protected)}.',
            f'  Решения по письмам: {morning_topics([mail for mail, _ in plan.approvals])} тем.',
        ])
        for event in plan.protected:
            lines.append(f'    {event.start:%H:%M}–{event.end:%H:%M} · {event.title}')
        lines.extend([
            f'  Задачи руководителя: {len(plan.leader_tasks)}.',
            *(f'    {task.title} · срок {task.due or "не указан"}' for task in plan.leader_tasks),
            '  Повторно всплывающие задачи',
            *(f'    {task.title} · {task.owner} · встреч {task.meeting_count}' for task in plan.recurring),
        ])

        handled = [(mail, triage.process(mail, registry.db)) for mail in inbox]
        mail_at = datetime.combine(today, profile.morning_at, profile.timezone) + timedelta(minutes=30)
        expense = Email(
            'demo-expense', mail_at,
            'Алексей Новиков', 'p07@company.example', 'подчинённый', f'{profile.id}@company.example',
            'Разовые внутренние расходы на курьера',
            'Согласуйте разовые внутренние расходы на курьера на сумму 15 000 ₽.', 'расходы',
        )
        decision = triage.process(expense, registry.db)
        actions = Counter(decision.action for _, decision in handled)
        lines.extend([
            '',
            f'{mail_at:%H:%M} · Разбор почты',
            f'  Во входящих {len(handled)} писем. После разбора ждут решения {actions[Action.ASK]}.',
            f'  Делегировано: {actions[Action.DELEGATE]}. В сводку: {actions[Action.DIGEST]}. '
            f'Авто: {actions[Action.AUTO]}. Рассылки и прочее: {actions[Action.IGNORE]}.',
        ])
        if decision.expense_kopecks is not None:
            lines.append(f'  Демо-запрос на {format_rub(decision.expense_kopecks)} утверждён. '
                         f'Запись расхода сохранена в журнале профиля {profile.id} на время прогона.')
        else:
            lines.append(f'  Демо-запрос на 15 000 ₽ передан руководителю. Лимит профиля: {profile.expense_limit_rub} ₽.')

        deadline = today + timedelta(days=profile.reminder_days)
        meeting = parse_protocol(f"""Операционная планёрка
Дата: {today}
## Поручения
- [ ] Алексей Новиков: {recurring}
- [ ] Мария Лебедева: Сверить доступность операторов поддержки; срок: {deadline}
- [ ] Ольга Смирнова: {first_closed}; срок: {today}
""", 'demo/standup.txt')
        lines.extend(['', '11:00 · Встреча и черновик протокола',
                      *(f'  {line}' for line in protocol_lines(meeting)), '',
                      '11:15 · Руководитель утвердил протокол (демо)'])
        approved_ids = registry.approve(meeting)
        lines.append(f'  Передано в реестр: {len(approved_ids)} поручения.')
        for task in registry.assignments(today):
            if task.id in approved_ids and task.meeting_count > 1:
                lines.append(f'  {task.title} · встреч {task.meeting_count}.')

        lines.extend(['', '11:16 · Рассылка исполнителям (локальная очередь)',
                      *(f'  {line}' for line in notice_lines(registry.dispatch(meeting.file, today)))])

        first_id = next(task.id for task in registry.assignments(today) if task.title == first_closed)
        registry.close(first_id, today)
        lines.extend(['', '16:00 · Контроль сроков',
                      f'  Ольга Смирнова отметила «{first_closed}» выполненным (демо).',
                      *(f'  {line}' for line in notice_lines(registry.remind(today)))])

        metrics = build_metrics(
            profile, today, handled, tasks, before, registry.assignments(today),
            closure_source='Закрытия с первой встречи рассчитаны на смоделированных событиях дня.',
        )
    lines.extend(['', '17:00 · Метрики', render_metrics(metrics)])
    return '\n'.join(lines), metrics


def main() -> int:
    parser = argparse.ArgumentParser(description='Сквозная демонстрация рабочего дня руководителя')
    parser.add_argument('--today', type=date.fromisoformat, default=moscow_today())
    parser.add_argument('--dataset', type=Path, default=DATASET)
    parser.add_argument('--profile', type=Path, default=DEFAULT_PROFILE)
    parser.add_argument('--json', type=Path)
    args = parser.parse_args()
    try:
        output, metrics = run_day(args.dataset, load_profile(args.profile), args.today)
        if args.json:
            write_json(args.json, metrics)
    except (OSError, ValueError, OverflowError) as exc:
        parser.error(str(exc))
    print(output)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
