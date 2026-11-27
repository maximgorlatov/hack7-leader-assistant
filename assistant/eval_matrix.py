"""Run the demo inbox through the production matrix and compare it with the CSV labels."""
from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from .mail_flow import MailFlow, QUESTIONS
from .models import DATASET, Action, Email
from .service import Service, _decision, _email
from .settings import Settings


def evaluate(dataset: Path, profiles: Path, profile: str) -> dict:
    with (dataset / 'inbox.csv').open(encoding='utf-8-sig', newline='') as source:
        labels = {row['id']: Action(row['expected_action']) for row in csv.DictReader(source)}
    with TemporaryDirectory(prefix='.mail-matrix-', dir=Path.cwd()) as state:
        settings = Settings(state=Path(state), dataset=dataset, profiles=profiles, dataset_profile=profile,
                            demo=True, managed_mail=True, mail_matrix=True)
        service = Service(settings, profile)
        total = service.reset_demo_mail()
        summary = MailFlow(service, 0, 0).summary()
        buckets = Counter(line.lane for line in summary.lines)
        with service.database() as db:
            groups = service._mail_groups(db)
            policies = {row['item']: _decision(row, 'policy').action
                        for row in db.execute('SELECT * FROM mail_matrix_items')}
            as_of, = db.execute('SELECT DISTINCT as_of FROM mail_matrix_demo').fetchone()
            proposals = {row[0] for row in db.execute('SELECT item FROM managed_mail_proposals')}
            automatic = {row[0] for row in db.execute("SELECT key FROM artifacts WHERE key LIKE 'mail:%'")}
            quarters, comparisons = Counter(), Counter()
            unsafe, differences, questions = [], [], []
            for group in groups.values():
                item = group[0]['id']
                mark = service._matrix_mark(db, item)
                if mark is None:
                    raise ValueError(f'Нет квадранта для группы {item}')
                mails: list[Email] = [_email(row) for row in group]
                if mark.question:
                    questions.append({'id': mails[0].id, 'subject': mails[0].subject,
                                      'reason': mark.question, 'copies': len(group)})
                for row, mail in zip(group, mails, strict=True):
                    expected, predicted = labels[mail.id], policies[row['id']]
                    effective = _decision(row).action
                    quarters[mark.quadrant] += 1
                    comparisons[expected, predicted] += 1
                    if expected != effective:
                        differences.append({'id': mail.id, 'expected': expected, 'effective': effective,
                                            'proposed': item in proposals})
                    if expected == Action.ASK and (
                        mark.quadrant.value >= 3 or effective != Action.ASK or row['resolution']
                        or f'mail:{item}' in automatic
                    ):
                        unsafe.append(mail.id)
            if sum(buckets.values()) != total or sum(comparisons.values()) != total:
                raise ValueError('Число строк на табло или в сверке расходится с исходным набором')
        return {
            'as_of': as_of,
            'total': total,
            'unique_groups': len(groups),
            'board': {str(index): buckets[index] for index in range(1, QUESTIONS + 1)},
            'preliminary_quadrants': {str(index): quarters[index] for index in range(1, 5)},
            'action_comparison': {expected: {predicted: count
                                          for (action, predicted), count in comparisons.items()
                                          if action == expected} for expected in Action},
            'matching_actions': sum(count for (expected, predicted), count in comparisons.items() if expected == predicted),
            'unsafe_expected_ask': unsafe,
            'effective_differences': differences,
            'questions': questions,
        }


def main() -> int:
    parser = argparse.ArgumentParser(description='Офлайн-сверка почтовой матрицы с expected_action')
    parser.add_argument('--dataset', type=Path, default=DATASET)
    parser.add_argument('--profiles', type=Path, default=Path('profiles'))
    parser.add_argument('--profile', default='p01')
    args = parser.parse_args()
    result = evaluate(args.dataset, args.profiles, args.profile)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(bool(result['unsafe_expected_ask']))


if __name__ == '__main__':
    raise SystemExit(main())
