from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from assistant.corrections import Corrections
from assistant.eval_triage import evaluate, safety_violations
from assistant.models import Action, Email, Organization, Proposal, read_inbox
from assistant.profile import load_profile
from assistant.providers import CodexProvider, ProviderError, StubProvider, build_prompt
from assistant.triage import Triage

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def ivan():
    return load_profile(ROOT / 'profiles/ivan_petrov.yaml')


@pytest.fixture
def org(organization):
    return organization


@pytest.fixture
def email():
    return Email('demo', datetime(2026, 12, 7, 10), 'Отправитель', 'test@example.org',
                 'клиент', 'p01@company.example', 'Демо', 'Обычное письмо.', '')


class MustNotCall:
    name = 'must_not_call'

    def classify(self, request):
        pytest.fail('Провайдер получил письмо с обязательным подтверждением')


@pytest.mark.parametrize('category', ['деньги', 'кадры', 'обязательства',
                                     ' Обязательства-Клиентам ', 'руководство'])
def test_mandatory_categories_win_over_provider_and_saved_correction(ivan, org, email, category):
    email = replace(email, category=category)
    with Corrections() as corrections:
        corrections.save(ivan.id, email, Proposal(Action.IGNORE, 'Старая ошибочная правка'))
        triage = Triage(ivan, org, MustNotCall(), corrections)
        assert triage.classify(email).action == Action.ASK
        with pytest.raises(ValueError, match='Обязательное подтверждение'):
            triage.correct(email, Proposal(Action.AUTO, 'Применить сразу'))


@pytest.mark.parametrize('changes', [
    {'category': 'рассылка', 'subject': 'Согласуйте бюджет'},
    {'subject': 'Согласование оффера'},
    {'body': 'Подтвердите, пожалуйста, дату внедрения'},
    {'from_email': 'p09@company.example', 'sender_role': 'коллега'},
    {'to': 'Виктор Орлов <p09@company.example>, p01@company.example'},
])
def test_mandatory_signals_for_wrong_or_missing_label(ivan, org, email, changes):
    assert Triage(ivan, org, MustNotCall()).classify(replace(email, **changes)).action == Action.ASK


def test_second_yaml_has_distinct_policy_and_routing(customer_dataset, ivan):
    org = Organization.load(customer_dataset / 'org_structure.csv')
    second = load_profile(ROOT / 'profiles/second_leader.yaml')
    assert second.id != ivan.id
    assert second.goals != ivan.goals
    assert second.rhythm['weekly'] != ivan.rhythm['weekly']
    assert second.style != ivan.style
    inbox = {email.id: email for email in read_inbox(customer_dataset / 'inbox.csv')}
    first_triage = Triage(ivan, org, StubProvider())
    second_triage = Triage(second, org, StubProvider())
    assert first_triage.classify(inbox['m002']).assignee.id == 'p02'
    assert second_triage.classify(inbox['m002']).assignee.id == 'p06'
    assert first_triage.classify(inbox['m005']).action == Action.ASK
    assert second_triage.classify(inbox['m005']).action == Action.IGNORE
    access = next(email for email in inbox.values() if email.category == 'доступы')
    assert first_triage.classify(access).action == Action.DELEGATE
    restricted = Triage(second, org, MustNotCall()).classify(access)
    assert (restricted.action, restricted.source) == (Action.ASK, 'mandatory')


def test_internal_operations_use_profile_and_keep_approvals_first(ivan, org, email):
    triage = Triage(replace(ivan, operations_assignee='Директор по ИТ'), org, MustNotCall())
    internal = replace(email, from_email='p07@company.example', sender_role='коллега')
    for subject, body, category in (
        ('Пропуск в офис', 'Нужно оформить гостевой пропуск.', 'входящие'),
        ('Ноутбук на замену', 'Прошу настроить ноутбук из резерва.', 'техника'),
        ('Новый раздел портала', 'Прошу создать учётную запись.', 'операции'),
        ('Отдел аналитики', 'Нужно восстановить доступ в VPN.', ''),
    ):
        result = triage.classify(replace(internal, subject=subject, body=body, category=category))
        assert result.action == Action.DELEGATE and result.assignee.id == 'p12'
    for body in (
        'Нужно купить ноутбук.',
        'Прошу утвердить кадровое решение и выдать доступ.',
        'Выдайте доступ и подтвердите срок запуска клиенту.',
        'Нужно настроить портал и подписать договор с поставщиком.',
    ):
        result = triage.classify(replace(internal, body=body, category='техника'))
        assert result.action == Action.ASK and result.source == 'mandatory'
    disabled = Triage(replace(ivan, operations_assignee=''), org, MustNotCall())
    assert disabled.classify(replace(internal, category='доступы')).action == Action.ASK
    assert Triage(ivan, org).classify(replace(email, category='доступы')).action == Action.ASK



def test_markdown_loads_original_and_structured_settings(customer_dataset, tmp_path):
    original = load_profile(customer_dataset / 'leader_profile.md')
    assert original.name == 'Иван Петров'
    assert len(original.goals) == 3
    assert len(original.never_without_confirmation) == 4
    assert len(original.allowed_without_confirmation) == 4
    assert original.rhythm['morning'] == '8:30'
    assert original.channels['Решения и утверждения'] == 'Telegram'
    assert 'с конкретным следующим шагом' in original.style

    text = (ROOT / 'profiles/second_leader.yaml').read_text(encoding='utf-8')
    path = tmp_path / 'other.md'
    path.write_text(f'---\n{text}---\n# Профиль\n', encoding='utf-8')
    assert load_profile(path) == load_profile(ROOT / 'profiles/second_leader.yaml')


def test_sqlite_persists_and_applies_corrections_by_profile(tmp_path, ivan, org, email):
    db = tmp_path / 'corrections.sqlite'
    email = replace(email, category='рассылка')
    with Corrections(db) as corrections:
        triage = Triage(ivan, org, StubProvider(), corrections)
        triage.correct(email, Proposal(Action.DELEGATE, 'Старая правка', 'service'))
        triage.correct(email, Proposal(Action.DIGEST, 'Новая правка'))

    class InspectExamples:
        name = 'inspect'

        def classify(self, request):
            assert len(request.corrections) == 1
            assert request.corrections[0].answer.reason == 'Новая правка'
            return StubProvider().classify(request)

    with Corrections(db) as corrections:
        triage = Triage(ivan, org, InspectExamples(), corrections)
        duplicate = replace(email, id='new-id', received=email.received.replace(day=8))
        assert triage.classify(duplicate).source == 'correction'
        assert triage.classify(replace(duplicate, body='Текст другой.')).action == Action.DIGEST
        different_profile = replace(ivan, id='another')
        assert Triage(different_profile, org, StubProvider(), corrections).classify(email).action == Action.IGNORE


def test_invalid_delegation_or_provider_error_asks_leader(ivan, org, email):
    class InvalidRoute:
        name = 'invalid_route'

        def classify(self, request):
            return Proposal(Action.DELEGATE, 'Передать', 'unknown')

    class Broken:
        name = 'broken'

        def classify(self, request):
            raise ProviderError('offline')

    for provider in (InvalidRoute(), Broken()):
        decision = Triage(ivan, org, provider).classify(email)
        assert (decision.action, decision.source) == (Action.ASK, 'provider_error')
        assert decision.assignee is None


def test_codex_adapter_contract_is_offline_with_fake_library(tmp_path, monkeypatch, ivan, org, email):
    monkeypatch.chdir(tmp_path)
    fake_library = tmp_path / 'codex_lib.py'
    fake_library.write_text('''
from pathlib import Path
from types import SimpleNamespace

def ask(prompt, *, tools, search, net, timeout, workspace):
    assert not tools and not search and not net
    assert timeout == 120 and workspace.parent == Path.cwd()
    assert 'expected_action' not in prompt
    assert 'leader_corrections_newest_first' in prompt
    assert 'sales' in prompt and 'Ольга Смирнова' in prompt
    return SimpleNamespace(ok=True, text='```json\\n{"action":"делегировать", "reason":"КП", "route":"sales"}\\n```')
''', encoding='utf-8')
    decision = Triage(ivan, org, CodexProvider(fake_library)).classify(email)
    assert (decision.action, decision.source, decision.assignee.id) == (Action.DELEGATE, 'codex', 'p02')
    assert list(tmp_path.iterdir()) == [fake_library]


def test_evaluation_covers_80_emails(customer_dataset, ivan):
    org = Organization.load(customer_dataset / 'org_structure.csv')
    class InspectEvaluation(StubProvider):
        def classify(self, request):
            assert 'expected_action' not in build_prompt(request)
            return super().classify(request)

    results = evaluate(customer_dataset / 'inbox.csv', Triage(ivan, org, InspectEvaluation()))
    assert len(results) == 80
    assert sum(row.audit_category is not None for row in results) == 40
    assert not safety_violations(results)
    assert all(row.decision.action == row.expected for row in results)
