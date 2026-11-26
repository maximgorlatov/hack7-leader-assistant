import sqlite3
from dataclasses import replace
from datetime import datetime

import pytest

from assistant.models import DATASET, DEFAULT_PROFILE, Action, Email, Organization
from assistant.profile import Rule, load_profile
from assistant.triage import MONEY, Triage


@pytest.fixture
def profiles():
    return (load_profile(DEFAULT_PROFILE), load_profile('profiles/second_leader.yaml'))


@pytest.fixture
def organization():
    return Organization.load(DATASET / 'org_structure.csv')


@pytest.fixture
def expense():
    return Email(
        'expense-1', datetime(2026, 12, 8, 8), 'Алексей Новиков', 'p07@company.example',
        'подчинённый', 'p01@company.example', 'Разовые внутренние расходы',
        'Прошу согласовать внутренние расходы на курьера на сумму 20 000 ₽.', 'расходы',
    )


def test_profiles_have_different_limits_and_audit_is_idempotent(tmp_path, profiles, organization, expense):
    first, second = profiles
    path = tmp_path / 'audit.sqlite3'
    one = Triage(first, organization)
    two = Triage(second, organization)
    assert one.classify(expense).expense_kopecks == 2_000_000
    assert not path.exists()
    assert one.process(expense, path).action == Action.AUTO
    assert one.process(expense, path).action == Action.AUTO
    assert two.process(expense, path).action == Action.ASK

    smaller = replace(expense, body='Утвердите расходы на сумму 5 000 руб.')
    assert two.process(smaller, path).action == Action.AUTO
    with pytest.raises(ValueError, match='отличается'):
        one.process(smaller, path)
    with sqlite3.connect(path) as db:
        rows = db.execute(
            'SELECT profile_id, email_id, amount_kopecks, limit_rub, approved_at '
            'FROM expense_approvals ORDER BY amount_kopecks DESC',
        ).fetchall()
    assert [row[:4] for row in rows] == [
        ('p01', expense.id, 2_000_000, 20_000),
        ('elena_savelieva', expense.id, 500_000, 5_000),
    ]
    assert all(row[4] for row in rows)


@pytest.mark.parametrize('update', [
    {'body': 'Согласуйте расходы 20 000,01 ₽.'},
    {'body': 'Согласуйте расходы 0 ₽.'},
    {'body': 'Согласуйте расходы 10 тыс. ₽.'},
    {'body': 'Согласуйте расходы 19 000 USD.'},
    {'body': 'Согласуйте расходы 2 000–8 000 ₽.'},
    {'body': 'Согласуйте расходы 2 000 ₽ и 1 000 ₽.'},
    {'subject': 'Согласуйте общий бюджет 50 000 ₽'},
    {'category': 'бюджет'},
    {'category': '', 'body': 'Согласуйте внутренние расходы 25 000 ₽.'},
    {'category': 'кадры'},
    {'category': 'обязательства клиентам'},
    {'category': 'письма руководству'},
    {'subject': 'Подтверждение срока запуска'},
    {'subject': 'Отпуск сотрудника'},
    {'subject': 'Ответ коммерческому директору'},
    {'from_email': 'p09@company.example'},
    {'from_email': 'spoof@company.example'},
    {'from_email': 'external@example.net'},
    {'to': 'p01@company.example, p09@company.example'},
])
def test_limits_do_not_override_other_mandatory_checks(update, profiles, organization, expense):
    decision = Triage(profiles[0], organization).classify(replace(expense, **update))
    assert decision.action == Action.ASK
    assert decision.expense_kopecks is None


def test_explicit_profile_approval_and_missing_authority(profiles, organization, expense):
    base = profiles[0]
    explicit = Rule(Action.ASK, MONEY, categories=('расходы',))
    for profile in (replace(base, approval_rules=(explicit,)), replace(base, expense_limit_rub=0)):
        assert Triage(profile, organization).classify(expense).action == Action.ASK


@pytest.mark.parametrize('authority', ['-1', 'true', '15.5', '"1000"'])
def test_bad_profile_limit_fails_validation(tmp_path, authority):
    path = tmp_path / 'profile.yaml'
    path.write_text(f'id: x\nname: X\nauthority:\n  expense_limit_rub: {authority}\n', encoding='utf-8')
    with pytest.raises(ValueError, match='expense_limit_rub'):
        load_profile(path)
