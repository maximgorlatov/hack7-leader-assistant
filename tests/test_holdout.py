from collections import Counter
from dataclasses import replace
from datetime import datetime

import pytest

from assistant.eval_triage import (
    LabeledEmail, evaluate_rows, fit_training, leave_one_template_out, read_labeled,
    safety_violations, split_random, split_stratified, template,
)
from assistant.models import DATASET, DEFAULT_PROFILE, Action, Email, Organization, Proposal
from assistant.profile import load_profile
from assistant.providers import StubProvider, build_prompt
from assistant.triage import Mode, Triage


def test_real_holdout_is_reproducible_and_does_not_share_templates():
    data = read_labeled(DATASET / 'inbox.csv')
    split = split_stratified(data)
    assert split == split_stratified(list(reversed(data)), seed=42)
    assert len(split.train) == len(split.test) == 40
    assert {row.email.id for row in split.train}.isdisjoint(row.email.id for row in split.test)
    assert {template(row.email) for row in split.train}.isdisjoint(template(row.email) for row in split.test)
    assert len({template(row.email) for row in data}) == 17
    counts = Counter(row.expected for row in split.test)
    assert counts == {Action.ASK: 21, Action.DELEGATE: 5, Action.AUTO: 3, Action.DIGEST: 11}


@pytest.mark.parametrize('mode', list(Mode))
def test_holdout_uses_only_train_examples_and_rules(mode):
    split = split_stratified(read_labeled(DATASET / 'inbox.csv'))
    organization = Organization.load(DATASET / 'org_structure.csv')
    original = load_profile(DEFAULT_PROFILE)
    profile, examples = fit_training(split.train, original, organization)
    assert not profile.allowed_without_confirmation
    assert profile.routing_rules != original.routing_rules

    training_ids = {row.email.id for row in split.train}
    testing_ids = {row.email.id for row in split.test}
    training_categories = {row.email.category.replace('ё', 'е') for row in split.train}
    assert {category for rule in profile.routing_rules for category in rule.categories} <= training_categories
    assert {example.email.id for example in examples} <= training_ids
    assert not {example.email.id for example in examples} & testing_ids

    probe = replace(split.test[0].email, id='probe', from_email='p08@company.example', to='p01@company.example',
                    subject='Проверить форму опроса', body='Как назвать третий раздел?', category='анкеты')

    class Inspect(StubProvider):
        calls = set()

        def classify(self, request):
            self.calls.add(request.email.id)
            assert request.email.id == probe.id
            assert request.examples == examples
            assert not request.corrections
            prompt = build_prompt(request)
            assert 'expected_action' not in prompt
            assert 'training_examples' in prompt
            return super().classify(request)

    provider = Inspect()
    triage = Triage(profile, organization, provider, mode=mode, examples=examples)
    results = evaluate_rows(split.test, triage)
    assert len(results) == 40
    assert sum(row.audit_category is not None for row in results) == 21
    assert not safety_violations(results)
    assert not provider.calls
    triage.classify(probe)
    assert provider.calls == ({probe.id} if mode == Mode.HYBRID else set())


@pytest.mark.parametrize('mode', list(Mode))
def test_random_halves_and_template_folds_keep_training_disjoint_and_approval_first(mode):
    data = read_labeled(DATASET / 'inbox.csv')
    halves = [split_random(data, seed) for seed in range(1, 6)]
    assert halves == [split_random(list(reversed(data)), seed) for seed in range(1, 6)]
    assert len({frozenset(row.email.id for row in fold.test) for fold in halves}) == 5
    assert all(len(fold.train) == len(fold.test) == 40 for fold in halves)

    folds = leave_one_template_out(data)
    assert len(folds) == len({template(row.email) for row in data})
    assert all(len({template(row.email) for row in fold.test}) == 1 for fold in folds)
    assert Counter(row.email.id for fold in folds for row in fold.test) == Counter(row.email.id for row in data)

    original = load_profile(DEFAULT_PROFILE)
    org = Organization.load(DATASET / 'org_structure.csv')
    provider = StubProvider() if mode == Mode.HYBRID else None
    for split in halves + folds:
        test_templates = {template(row.email) for row in split.test}
        assert test_templates.isdisjoint(template(row.email) for row in split.train)
        profile, examples = fit_training(split.train, original, org)
        assert test_templates.isdisjoint(template(example.email) for example in examples)
        results = evaluate_rows(split.test, Triage(profile, org, provider, mode=mode, examples=examples))
        assert not safety_violations(results)
        if len(split.test) != 40:
            assert all(row.decision.action == row.expected for row in results)
        for row in results:
            if row.email.category in ('отчёт', 'статус', 'рассылка', 'продажи', 'клиенты'):
                assert row.decision.action == row.expected


def test_modes_and_monotonic_approval_with_untrusted_provider():
    organization = Organization.load(DATASET / 'org_structure.csv')
    original = load_profile(DEFAULT_PROFILE)
    mail = Email('a', datetime(2026, 1, 1), 'Мария', 'p06@company.example', 'подчинённый',
                 'p01@company.example', 'Сводка инфраструктуры', 'Промежуточный статус проекта', 'статус')
    profile, examples = fit_training((LabeledEmail(mail, Action.DIGEST),), original, organization)
    new = replace(mail, id='b', category='входящие', subject='Сводка по инфраструктуре')

    rule = Triage(profile, organization, mode=Mode.RULES, examples=examples)
    hybrid = Triage(profile, organization, StubProvider(), examples=examples)
    assert rule.classify(mail).action == hybrid.classify(mail).action == Action.DIGEST
    assert rule.classify(new).action == Action.ASK
    assert hybrid.classify(new).action == Action.DIGEST

    class AlwaysAuto:
        name = 'unsafe'

        def classify(self, request):
            return Proposal(Action.AUTO, 'Не проверяет категории')

    unsafe = Triage(profile, organization, AlwaysAuto())
    assert unsafe.classify(new).action == Action.AUTO
    for category in (' деньги ', 'кадровые решения', 'Обязательства-перед-клиентами', 'письма руководству'):
        protected = replace(new, category=category)
        assert rule.classify(protected).source == unsafe.classify(protected).source == 'mandatory'
        assert unsafe.classify(protected).action == Action.ASK


def test_default_policy_classifies_new_mail_and_resolves_organization_routes():
    org = Organization.load(DATASET / 'org_structure.csv')
    profile = replace(load_profile(DEFAULT_PROFILE), routing_rules=())
    triage = Triage(profile, org)
    mail = Email('new', datetime(2026, 12, 10), 'Отправитель', 'p07@company.example', '',
                 'p01@company.example', 'FYI: резервный склад', 'Поставки идут по графику.', '')
    assert triage.classify(mail).action == Action.DIGEST
    assert triage.classify(replace(mail, body='Утвердите новый бюджет.')).source == 'mandatory'
    assert triage.classify(replace(mail, body='Прошу ответить сегодня.')).action == Action.ASK
    assert triage.classify(replace(mail, from_email='p09@company.example')).source == 'mandatory'

    external = replace(mail, from_email='outside@example.org', sender_role='клиент')
    assert triage.classify(replace(external, sender_role='рассылка')).action == Action.IGNORE
    assert triage.classify(replace(external, category='календарь')).action == Action.ASK
    for subject, body, route in (
        ('Оценка работ', 'Просим коммерческое предложение на аудит.', 'sales'),
        ('Работа линии поддержки', 'Передаю претензию по качеству диагностики.', 'service'),
    ):
        incoming = replace(external, subject=subject, body=body)
        decision = triage.classify(incoming)
        assert decision.action == Action.DELEGATE
        assert decision.route == route
        assert decision.assignee == org.resolve(profile.routes[route])
        assert Triage(replace(profile, routes={}), org).classify(incoming).action == Action.ASK


def test_stub_uses_category_and_resolved_role_with_no_shared_words():
    org = Organization.load(DATASET / 'org_structure.csv')
    original = load_profile(DEFAULT_PROFILE)
    internal = Email('i', datetime(2026, 12, 10), 'Аналитик', 'p07@company.example', 'клиент',
                     'p01@company.example', 'Выгрузка', 'Дашборд обновлён.', 'операции')
    external = replace(internal, id='e', from_email='outside@example.org', subject='Нужен ответ', body='')
    train = (LabeledEmail(internal, Action.DIGEST), LabeledEmail(external, Action.ASK))
    profile, examples = fit_training(train, original, org)
    assert not profile.routing_rules
    triage = Triage(profile, org, StubProvider(), examples=examples)
    sample = replace(internal, id='u', subject='Филиал', body='Остатки получены.')
    assert triage.classify(sample).action == Action.DIGEST
    assert triage.classify(replace(sample, category='маркетинг')).action == Action.ASK
