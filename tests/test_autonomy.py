from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from assistant.autonomy import DecisionKey, Feedback, MailDecision, allowed
from assistant.models import Email
from assistant.profile import profile_from_data
from assistant.service import Service
from assistant.settings import Settings

NOW = datetime(2026, 12, 8, 10, tzinfo=ZoneInfo('Europe/Moscow'))
DELEGATE = MailDecision(DecisionKey('delegate', 'аналитика', 'p07'), 'Собрать цифры за неделю')
SECOND = MailDecision(DecisionKey('delegate', 'аналитика', 'p04'), 'Сверить цифры с витриной')
REPLY = MailDecision(DecisionKey('reply', 'status-v1'), 'Запрос получил. Проверю цифры.')


@pytest.fixture
def service(tmp_path, org_dataset):
    return Service(Settings(dataset=org_dataset, state=tmp_path, profiles=Path('profiles'), demo=True), 'p01', clock=lambda: NOW)


def email(number=0, **changes):
    source = Email(f'id-{number}', NOW, 'Анна Волкова', 'p04@company.example', 'подчинённый',
                   'p01@company.example', f'Данные за неделю {number}', 'Проверьте цифры.', 'аналитика')
    return replace(source, **changes)


def test_ten_confirmations_dispatch_and_report_once(service):
    drafts = (DELEGATE, SECOND)
    for i in range(9):
        state = service.record_mail_feedback(email(i), drafts, Feedback.CONFIRMED)
        assert all(rule.confirmations == i + 1 and not rule.automatic for rule in state)
    assert service.execute_autonomous_mail(email(20), drafts) is None
    copy = replace(email(8), id='same-message-copy')
    assert service.record_mail_feedback(copy, drafts, Feedback.CONFIRMED)[0].confirmations == 9
    assert all(rule.automatic for rule in service.record_mail_feedback(email(9), drafts, Feedback.CONFIRMED))
    assert service.pending_autonomy_reports() == ()

    report = service.execute_autonomous_mail(email(20), drafts)
    for text in ('Получил письмо', 'Алексей Новиков', 'Анна Волкова', 'Сверить цифры', 'Слежу за ответами'):
        assert text in report
    (report_id, saved), = service.pending_autonomy_reports()
    assert saved == report
    service.acknowledge_autonomy_report(report_id)
    assert service.execute_autonomous_mail(email(20), drafts) == report
    assert not service.pending_autonomy_reports()

    # The reader can ingest an already processed source without resending.
    assert service.ingest(emails=[email(20)]) == 1
    with service.database() as db:
        rows = db.execute('SELECT kind, recipient FROM artifacts ORDER BY rowid').fetchall()
        assert [tuple(row) for row in rows] == [
            ('autonomous_assignment', 'p07@company.example'), ('autonomous_assignment', 'p04@company.example'),
        ]
        assert db.execute('SELECT count(*) FROM followup_tasks').fetchone()[0] == 2
        assert db.execute('SELECT resolution FROM mail_items').fetchone()[0] == 'autonomous'


def test_edits_cancellations_and_toggle(service):
    drafts = (DELEGATE, SECOND)
    for i in range(10):
        service.record_mail_feedback(email(i), drafts, Feedback.CONFIRMED)
    edited, = service.record_mail_feedback(email(1), (DELEGATE,), Feedback.EDITED)
    assert edited.confirmations == 10 and edited.review_required and not edited.automatic
    assert service.record_mail_feedback(email(1), (DELEGATE,), Feedback.CONFIRMED) == (edited,)
    assert service.execute_autonomous_mail(email(19), (DELEGATE,)) is None
    for i in range(20, 24):
        service.record_mail_feedback(email(i), (DELEGATE,), Feedback.CONFIRMED)
    assert service.record_mail_feedback(email(24), (DELEGATE,), Feedback.CANCELLED)[0].confirmations == 0
    other = next(rule for rule in service.autonomy_rules() if rule.key == SECOND.key)
    assert other.automatic
    assert not service.set_autonomy(SECOND.key, False).automatic
    assert service.execute_autonomous_mail(email(30), (SECOND,)) is None
    assert service.record_mail_feedback(email(30), (SECOND,), Feedback.CONFIRMED)[0].confirmations == 0
    assert service.set_autonomy(SECOND.key, True).confirmations == 0


def test_reply_template_and_profile_threshold(service):
    service.profile = replace(service.profile, autonomy_threshold=2)
    service.record_mail_feedback(email(1), (REPLY,), Feedback.CONFIRMED)
    assert service.execute_autonomous_mail(email(3), (REPLY,)) is None
    assert service.record_mail_feedback(email(2), (REPLY,), Feedback.CONFIRMED)[0].automatic
    rewritten = replace(REPLY, text='Предлагаю перенести сверку на среду.')
    assert service.execute_autonomous_mail(email(3), (rewritten,)) is None
    assert 'status-v1' in service.execute_autonomous_mail(email(3), (REPLY,))
    assert service.record_mail_feedback(email(4), (rewritten,), Feedback.CONFIRMED)[0].confirmations == 1
    assert service.execute_autonomous_mail(email(5), (REPLY,)) is None
    assert profile_from_data({'id': 'p01', 'name': 'Иван', 'autonomy_threshold': 2}).autonomy_threshold == 2
    with pytest.raises(ValueError, match='autonomy_threshold'):
        profile_from_data({'id': 'p01', 'name': 'Иван', 'autonomy_threshold': 0})


@pytest.mark.parametrize(('incoming', 'decision'), [
    ({'category': 'кадры'}, REPLY),
    ({'category': 'обязательства клиентам'}, REPLY),
    ({'category': 'внешние'}, REPLY),
    ({'category': 'руководство'}, REPLY),
    ({'from_email': 'outsider@example.org'}, REPLY),
    ({}, replace(DELEGATE, amount_kopecks=2_000_001)),
    ({}, replace(DELEGATE, text='Отправить партнёру подтверждение')),
    ({}, replace(DELEGATE, personnel=True)),
    ({}, replace(DELEGATE, customer_commitment=True)),
    ({}, replace(DELEGATE, external=True)),
])
def test_protected_items_never_train_or_execute(service, incoming, decision):
    for i in range(10):
        service.record_mail_feedback(email(i), (decision,), Feedback.CONFIRMED)
    protected = email(11, **incoming)
    assert service.execute_autonomous_mail(protected, (decision,)) is None
    before = service.autonomy_rules()
    service.record_mail_feedback(protected, (decision,), Feedback.CONFIRMED)
    assert service.autonomy_rules() == before


def test_expense_requires_verified_amount_within_limit(service):
    mail = email(category='расходы', subject='Внутренние расходы',
                 body='Прошу согласовать внутренние расходы на сумму 20 000 руб.')
    with service.database() as db:
        triage = service._triage(db)
        assert allowed(triage, mail, replace(REPLY, amount_kopecks=2_000_000))
        assert not allowed(triage, mail, replace(REPLY, amount_kopecks=2_000_001))
        assert not allowed(triage, mail, REPLY)
        assert not allowed(triage, mail, replace(REPLY, amount_kopecks=2_000_000,
                                                text='Оплатить 200 000 рублей.'))


def test_autonomous_batch_rollback_when_a_deadline_is_invalid(service):
    service.profile = replace(service.profile, autonomy_threshold=1)
    service.record_mail_feedback(email(1), (DELEGATE, SECOND), Feedback.CONFIRMED)
    invalid = replace(SECOND, respond_by=NOW.replace(tzinfo=None))
    with pytest.raises(ValueError, match='часовым поясом'):
        service.execute_autonomous_mail(email(2), (DELEGATE, invalid))
    with service.database() as db:
        assert db.execute('SELECT count(*) FROM artifacts').fetchone()[0] == 0
    assert service.execute_autonomous_mail(email(2), (DELEGATE, SECOND))


def test_manual_approvals_dispatch_and_unlock_automation_atomically(service):
    service.profile = replace(service.profile, autonomy_threshold=2)
    service.approve_proposed_mail(email(1), (DELEGATE,))
    service.approve_proposed_mail(email(1), (DELEGATE,))
    assert service.autonomy_rules()[0].confirmations == 1
    service.approve_proposed_mail(email(2), (DELEGATE,), unchanged=False)
    edited, = service.autonomy_rules()
    assert edited.confirmations == 1 and edited.review_required
    service.approve_proposed_mail(email(3), (DELEGATE,))
    assert service.autonomy_rules()[0].automatic
    service.approve_proposed_mail(email(4), (DELEGATE,))
    assert service.autonomy_rules()[0].automatic
    assert service.pending_autonomy_reports() == ()
    assert service.execute_autonomous_mail(email(4), (DELEGATE,)) is None
    assert service.execute_autonomous_mail(email(5), (DELEGATE,))
    with service.database() as db:
        counts = db.execute('SELECT kind, count(*) FROM artifacts GROUP BY kind')
        assert dict(counts) == {'approved_assignment': 4, 'autonomous_assignment': 1}


def test_existing_trust_table_retains_confirmations_after_migration(service):
    with service.database() as db, db:
        db.execute("""
            CREATE TABLE autonomy_trust (
                profile_id TEXT NOT NULL, key TEXT NOT NULL, confirmations INTEGER NOT NULL,
                enabled INTEGER NOT NULL, template_text TEXT, PRIMARY KEY (profile_id, key)
            )
        """)
        db.execute('INSERT INTO autonomy_trust VALUES (?, ?, 10, 1, NULL)',
                   (service.profile.id, DELEGATE.key.storage_key))
    ready, = service.autonomy_rules()
    assert ready.confirmations == 10 and ready.automatic
    pending, = service.record_mail_feedback(email(41), (DELEGATE,), Feedback.EDITED)
    assert pending.confirmations == 10 and pending.review_required
    ready, = service.record_mail_feedback(email(42), (DELEGATE,), Feedback.CONFIRMED)
    assert ready.confirmations == 11 and ready.automatic
