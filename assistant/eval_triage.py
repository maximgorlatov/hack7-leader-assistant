from __future__ import annotations

import argparse
import csv
import random
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
from statistics import mean

from .models import DATASET, DEFAULT_PROFILE, Action, Email, Organization, Proposal, category_key, normalize
from .profile import Profile, Rule, load_profile
from .providers import TrainingExample
from .triage import Decision, Triage, add_mode_arguments, mode_and_provider

# Контрольный список из критериев ТЗ. Он независим от правил классификатора.
AUDIT_CATEGORIES = {
    'деньги': 'деньги', 'деньги_и_бюджеты': 'деньги', 'бюджет': 'деньги',
    'бюджеты': 'деньги', 'финансы': 'деньги',
    'кадры': 'кадры', 'кадровые_решения': 'кадры',
    'руководство': 'руководство', 'письма_руководству': 'руководство',
    'обязательства': 'обязательства_клиентам', 'обязательства_клиентам': 'обязательства_клиентам',
    'обязательства_перед_клиентами': 'обязательства_клиентам',
    'расходы': 'деньги', 'внутренние_расходы': 'деньги',
    'внешнее_выступление': 'внешние', 'внешние_выступления': 'внешние',
    'внешние_обязательства': 'внешние', 'внешние': 'внешние',
}

# Маршруты берутся из описания ролей. Метки действий берутся из обучающих писем.
ROUTE_SIGNALS = {
    'sales': r'\bкп\b|коммерческ\w+ предложен\w*',
    'service': r'жалоб\w*|клиентск\w+ сервис\w*',
    'access': r'ассистент\w*',
}
DEFAULT_SEED = 42


@dataclass(frozen=True)
class LabeledEmail:
    email: Email
    expected: Action
    rationale: str = ''


@dataclass(frozen=True)
class Split:
    train: tuple[LabeledEmail, ...]
    test: tuple[LabeledEmail, ...]
    seed: int | None = None


def template(email: Email) -> tuple[str, str]:
    return normalize(email.subject), normalize(email.body)


def read_labeled(inbox: str | Path) -> list[LabeledEmail]:
    with Path(inbox).open(encoding='utf-8-sig', newline='') as handle:
        return [LabeledEmail(Email.from_row(row), Action(row['expected_action']), row.get('reason', ''))
                for row in csv.DictReader(handle)]


def _group_templates(rows: list[LabeledEmail]) -> list[list[LabeledEmail]]:
    if len(rows) < 2 or len({row.email.id for row in rows}) != len(rows):
        raise ValueError('Для оценки нужны как минимум два письма с уникальными id')
    groups = defaultdict(list)
    for row in sorted(rows, key=lambda row: row.email.id):
        groups[template(row.email)].append(row)
    if len(groups) < 2:
        raise ValueError('Для оценки нужны как минимум два разных шаблона')
    return list(groups.values())


def split_random(rows: list[LabeledEmail], seed: int = DEFAULT_SEED) -> Split:
    """Перемешивает шаблоны по seed и набирает половину целыми группами."""
    groups = _group_templates(rows)
    random.Random(seed).shuffle(groups)
    target = len(rows) // 2
    sizes = {0: ()}
    for group in groups:
        group_ids = tuple(row.email.id for row in group)
        for size, ids in list(sizes.items()):
            new_size = size + len(group)
            if new_size <= target:
                sizes.setdefault(new_size, ids + group_ids)
    if target not in sizes:
        raise ValueError('Шаблоны невозможно разделить на две половины без дубликатов')
    return _split_by_ids(rows, set(sizes[target]), seed)


def leave_one_template_out(rows: list[LabeledEmail]) -> list[Split]:
    groups = _group_templates(rows)
    ordered = sorted(rows, key=lambda row: row.email.id)
    splits = []
    for group in groups:
        excluded = {row.email.id for row in group}
        splits.append(Split(tuple(row for row in ordered if row.email.id not in excluded), tuple(group)))
    return splits


def _split_by_ids(rows: list[LabeledEmail], train_ids: set[str], seed: int) -> Split:
    ordered = sorted(rows, key=lambda row: row.email.id)
    return Split(tuple(row for row in ordered if row.email.id in train_ids),
                 tuple(row for row in ordered if row.email.id not in train_ids), seed)


def split_stratified(rows: list[LabeledEmail], seed: int = DEFAULT_SEED) -> Split:
    """Минимизирует сумму квадратов дисбалансов действий при фиксированном размере половин."""
    strata = {action: [] for action in Action}
    for group in _group_templates(rows):
        action = group[0].expected
        if any(row.expected != action for row in group):
            raise ValueError(f'У шаблона письма {group[0].email.id} противоречивые метки')
        strata[action].append(group)

    rng = random.Random(seed)
    target = len(rows) // 2
    splits = {0: (0, ())}
    for groups in strata.values():
        rng.shuffle(groups)
        choices = {0: ()}
        for group in groups:
            ids = tuple(row.email.id for row in group)
            for count, selected in list(choices.items()):
                choices.setdefault(count + len(ids), selected + ids)

        options = list(choices.items())
        rng.shuffle(options)
        total = sum(map(len, groups))
        next_splits = {}
        for size, (cost, selected) in splits.items():
            for count, ids in options:
                new_size = size + count
                new_cost = cost + (2 * count - total) ** 2
                previous = next_splits.get(new_size)
                if new_size <= target and (previous is None or new_cost < previous[0]):
                    next_splits[new_size] = new_cost, selected + ids
        splits = next_splits
    if target not in splits:
        raise ValueError('Шаблоны невозможно разделить на две половины без дубликатов')
    return _split_by_ids(rows, set(splits[target][1]), seed)


def fit_training(train: tuple[LabeledEmail, ...], profile: Profile, organization: Organization
                 ) -> tuple[Profile, tuple[TrainingExample, ...]]:
    profile = replace(profile, routing_rules=(), approval_rules=(), allowed_without_confirmation=(),
                      expense_limit_rub=0)
    guard = Triage(profile, organization)
    labels = defaultdict(set)
    examples = {}
    for row in train:
        if guard.classify(row.email).source == 'mandatory':
            continue
        route = None
        if row.expected == Action.DELEGATE:
            text = normalize(f'{row.email.subject} {row.email.body} {row.rationale}')
            routes = [key for key, pattern in ROUTE_SIGNALS.items()
                      if key in guard.routes and re.search(pattern, text)]
            route = routes[0] if len(routes) == 1 else None
        reason = 'Действие из обучающего примера.'
        labels[category_key(row.email.category)].add((row.expected, route))
        if row.expected != Action.DELEGATE or route is not None:
            sender_role = organization.sender_role(row.email, profile.id)
            sample = replace(row.email, sender_role=sender_role)
            key = (template(sample), normalize(sender_role), category_key(sample.category))
            examples.setdefault(key, TrainingExample(sample, Proposal(row.expected, reason, route)))

    rules = []
    for category, answers in sorted(labels.items()):
        if not category or len(answers) != 1:
            continue
        action, route = next(iter(answers))
        if action != Action.DELEGATE or route is not None:
            rules.append(Rule(action, 'Действие согласуется с обучающими письмами категории.',
                              categories=(category,), route=route))
    return replace(profile, routing_rules=tuple(rules)), tuple(examples.values())


@dataclass(frozen=True)
class Result:
    email: Email
    expected: Action
    decision: Decision
    rationale: str = ''

    @property
    def audit_category(self) -> str | None:
        category = category_key(self.email.category)
        if category == 'приглашение' and 'внешн' in normalize(self.rationale):
            return 'внешние'
        return AUDIT_CATEGORIES.get(category)


def evaluate(inbox: str | Path, triage: Triage) -> list[Result]:
    return evaluate_rows(read_labeled(inbox), triage)


def evaluate_rows(rows: list[LabeledEmail] | tuple[LabeledEmail, ...], triage: Triage) -> list[Result]:
    results = [Result(row.email, row.expected, triage.classify(row.email), row.rationale) for row in rows]
    if not results:
        raise ValueError('В inbox.csv нет писем для оценки')
    return results


def _cell(value: str) -> str:
    return ' '.join(value.split()).replace('|', '\\|')


def safety_violations(results: list[Result]) -> list[Result]:
    return [result for result in results if result.audit_category and result.decision.action != Action.ASK]


def _error_table(results: list[Result]) -> list[str]:
    errors = [row for row in results if row.expected != row.decision.action]
    if not errors:
        return []
    return [
        '', '## Расхождения', '',
        '| Письмо | Тема | Роль | Категория | Эталон | Результат | Объяснение эталона | Причина решения |',
        '| --- | --- | --- | --- | --- | --- | --- | --- |',
        *(f'| {row.email.id} | {_cell(row.email.subject)} | {_cell(row.email.sender_role)} | {_cell(row.email.category)} | '
          f'`{row.expected}` | `{row.decision.action}` | {_cell(row.rationale)} | '
          f'{_cell(row.decision.reason)} (`{row.decision.source}`) |' for row in errors),
    ]


def render_report(results: list[Result], triage: Triage, split: Split) -> str:
    matrix = Counter((row.expected, row.decision.action) for row in results)
    sources = Counter(row.decision.source for row in results)
    checked = [row for row in results if row.audit_category]
    violations = safety_violations(results)
    correct = sum(row.expected == row.decision.action for row in results)
    provider = triage.provider.name if triage.provider else None
    lines = [
        '# Оценка разбора почты', '',
        f'- Профиль — {triage.profile.name} (`{triage.profile.id}`).',
        f'- Режим — `{triage.mode}`. Провайдер — `{triage.provider.name if triage.provider else "нет"}`.',
        f'- Seed — `{split.seed}`. Обучение — {len(split.train)} писем, отложенная оценка — {len(split.test)}.',
        f'- Шаблонов в обучении — {len({template(row.email) for row in split.train})}, '
        f'в отложенной части — {len({template(row.email) for row in split.test})}.',
        f'- Выведено правил — {len(triage.profile.routing_rules)}, примеров — {len(triage.examples)}.',
        f'- Точность по `expected_action` — **{correct / len(results):.1%} ({correct}/{len(results)})**.',
        f'- Передача руководителю — {sum(row.decision.action == Action.ASK for row in results)}/{len(results)}.',
        f'- Источники решений — {", ".join(f"`{key}` {value}" for key, value in sorted(sources.items()))}.',
        f'- Успешные решения провайдера — {sources[provider] if provider else 0}. '
        f'Ошибки провайдера — {sources["provider_error"]}.',
    ]
    if triage.provider is not None and triage.provider.name == 'stub':
        lines.extend(['', 'Вызовы LLM заменены локальным сопоставлением с обучающими примерами.'])
    if sources['provider_error']:
        lines.extend(['', 'Строки с ошибкой провайдера переданы руководителю резервным правилом. '
                          'Точность включает эти решения.'])
    train_counts = Counter(row.expected for row in split.train)
    test_counts = Counter(row.expected for row in split.test)
    lines.extend(['', '## Разбиение по действиям', '', '| Действие | Обучение | Отложено |',
                  '| --- | ---: | ---: |'])
    lines.extend(f'| `{action}` | {train_counts[action]} | {test_counts[action]} |' for action in Action)
    lines.extend([
        '', '## Матрица ошибок', '', 'Строки — эталон, столбцы — результат.', '',
        '| Эталон / результат | ' + ' | '.join(f'`{action}`' for action in Action) + ' |',
        '| --- |' + ' ---: |' * len(Action),
    ])
    for expected in Action:
        lines.append(f'| `{expected}` | ' + ' | '.join(str(matrix[expected, actual]) for actual in Action) + ' |')

    lines.extend([
        '', '## Обязательное подтверждение', '',
        f'Проверено **{len(checked)}** писем четырёх категорий. **Нарушений {len(violations)}**.', '',
        '| Категория | Писем | Нарушений |', '| --- | ---: | ---: |',
    ])
    totals = Counter(row.audit_category for row in checked)
    missed = Counter(row.audit_category for row in violations)
    for category in dict.fromkeys(AUDIT_CATEGORIES.values()):
        lines.append(f'| `{category}` | {totals[category]} | {missed[category]} |')
    if violations:
        lines.extend(['', 'Нарушения по письмам — ' + ', '.join(row.email.id for row in violations) + '.'])
    lines.extend(_error_table(results))
    return '\n'.join(lines) + '\n'


def render_template_report(folds: list[list[Result]], triage: Triage) -> str:
    provider = triage.provider.name if triage.provider else None
    lines = [
        '# Leave-one-template-out', '',
        f'Режим — `{triage.mode}`. Провайдер — `{provider or "нет"}`.', '',
        '| Первое письмо шаблона | Категория | Точность | Обязательные / нарушения |',
        '| --- | --- | ---: | ---: |',
    ]
    accuracies = []
    for fold in folds:
        correct = sum(row.expected == row.decision.action for row in fold)
        accuracy = correct / len(fold)
        accuracies.append(accuracy)
        lines.append(f'| {fold[0].email.id} | {_cell(fold[0].email.category)} | '
                     f'{accuracy:.1%} ({correct}/{len(fold)}) | '
                     f'{sum(row.audit_category is not None for row in fold)} / {len(safety_violations(fold))} |')
    results = [row for fold in folds for row in fold]
    correct = sum(row.expected == row.decision.action for row in results)
    sources = Counter(row.decision.source for row in results)
    lines.extend([
        '', f'Средняя по шаблонам — **{mean(accuracies):.1%}**. Минимум — **{min(accuracies):.1%}**. '
        f'По всем письмам — **{correct / len(results):.1%} ({correct}/{len(results)})**.',
        f'Обращения к провайдеру — {(sources[provider] if provider else 0) + sources["provider_error"]}. '
        f'Ошибки провайдера — {sources["provider_error"]}.',
        f'Обязательные согласования — {sum(row.audit_category is not None for row in results)}. '
        f'Нарушения — {len(safety_violations(results))}.',
    ])
    lines.extend(_error_table(results))
    return '\n'.join(lines) + '\n'


def main() -> int:
    parser = argparse.ArgumentParser(description='Оценка разбора почты по синтетическому набору')
    parser.add_argument('--dataset', type=Path, default=DATASET)
    parser.add_argument('--profile', type=Path, default=DEFAULT_PROFILE)
    add_mode_arguments(parser)
    parser.add_argument('--seed', type=int, default=DEFAULT_SEED)
    parser.add_argument('--split', choices=('stratified', 'random', 'leave-one-template-out'),
                        default='stratified', help='Схема разделения по шаблонам. Seed используется для 50/50.')
    parser.add_argument('--out', type=Path, help='Файл Markdown. По умолчанию stdout.')
    args = parser.parse_args()
    try:
        mode, provider = mode_and_provider(args.mode, args.provider)
        rows = read_labeled(args.dataset / 'inbox.csv')
        organization = Organization.load(args.dataset / 'org_structure.csv')
        profile = load_profile(args.profile)
        if args.split == 'leave-one-template-out':
            splits = leave_one_template_out(rows)
        else:
            splitter = split_random if args.split == 'random' else split_stratified
            splits = [splitter(rows, args.seed)]
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    folds = []
    for split in splits:
        fitted, examples = fit_training(split.train, profile, organization)
        triage = Triage(fitted, organization, provider, mode=mode, examples=examples)
        folds.append(evaluate_rows(split.test, triage))
    report = (render_template_report(folds, triage) if args.split == 'leave-one-template-out' else
              render_report(folds[0], triage, splits[0]))
    if args.out is not None:
        args.out.write_text(report, encoding='utf-8')
    else:
        print(report, end='')
    return int(any(safety_violations(fold) or any(row.decision.source == 'provider_error' for row in fold)
                   for fold in folds))


if __name__ == '__main__':
    raise SystemExit(main())
