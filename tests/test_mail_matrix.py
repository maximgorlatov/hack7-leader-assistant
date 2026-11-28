from collections import Counter
from dataclasses import replace
from datetime import UTC
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from telegram.request import HTTPXRequest

from assistant import bot as telegram
from assistant.autonomy import Feedback
from assistant.eval_matrix import evaluate
from assistant.mail_flow import MailFlow, QUESTIONS
from assistant.mail_matrix import Quadrant
from assistant.models import Action, read_inbox
from assistant.service import Service, _decision
from test_integrations import run_async
from test_leader_day import GROUP, FakeTelegram, config


def test_customer_snapshot_matches_expected_actions_and_holds_sensitive_mail(customer_dataset):
    result = evaluate(customer_dataset, Path('profiles'), 'p01')
    assert result['total'] == result['matching_actions'] == 80
    assert not result['unsafe_expected_ask']
    assert sum(result['board'].values()) == result['total']
    assert len(result['questions']) == 5
    assert result['board']['5'] == sum(row['copies'] for row in result['questions'])
    assert result['board']['3'] > 0 and result['board']['4'] > 0
    assert result['action_comparison'][Action.ASK] == {Action.ASK: 40}


def test_queue_starts_with_quadrant_one_then_two_and_questions(customer_dataset, config):
    service = Service(replace(config, dataset=customer_dataset, demo=True, mail_matrix=True), 'p01')
    assert service.reset_demo_mail() == 80
    flow = MailFlow(service, GROUP, 3)
    sequence = []
    while True:
        view = flow.view()
        if view.question:
            sequence.append(QUESTIONS)
            break
        assert view.cards and view.mark
        sequence.append(view.mark.quadrant)
        for card in view.cards:
            service.finish_mail_card(card.item, card.response.revision, skip=True)
    assert sequence == sorted(sequence)
    assert set(sequence) == {Quadrant.STRATEGIC, Quadrant.CRITICAL, QUESTIONS}


def test_questions_learn_from_a_dataset_letter_and_cannot_override_approval(customer_dataset, config):
    inbox = {mail.id: mail for mail in read_inbox(customer_dataset / 'inbox.csv')}
    service = Service(replace(config, dataset=customer_dataset, demo=True, mail_matrix=True), 'p01',
                      clock=lambda: inbox['m080'].received.replace(tzinfo=UTC))
    service.ingest(emails=[inbox['m002'], inbox['m005']])
    flow = MailFlow(service, GROUP, 3)
    view = flow.view('open', lane=QUESTIONS)
    item, email, _ = view.question
    assert email.id == 'm002'
    with pytest.raises(ValueError, match='квадрант'):
        service.mail_card(item)
    flow.resolve_question(item, Quadrant.ROUTINE, view.state.generation)
    service.ingest(emails=[inbox['m006']])
    with service.database() as db:
        marks = service._matrix_mark(db, item)
        assert marks.quadrant == Quadrant.ROUTINE and not marks.question
        assert db.execute("SELECT resolution FROM mail_items WHERE source_id='m006'").fetchone()[0] == 'matrix_routine'
        assert db.execute("SELECT count(*) FROM artifacts WHERE kind='mail_delegated'").fetchone()[0] == 1
    metrics = service.metrics()
    assert (metrics['mail_total'], metrics['mail_autonomous'], metrics['mail_pending'], metrics['mail_decided']) == (3, 0, 1, 2)
    with service.database() as db, db:
        db.execute('DROP TABLE mail_leader_reviews')  # Состояние до появления отметок о ручном разборе.
    assert service.metrics() == metrics

    view = flow.view('open', lane=QUESTIONS)
    item, email, _ = view.question
    assert email.id == 'm005'
    flow.resolve_question(item, Quadrant.DIGEST, view.state.generation)
    flow.resolve_question(item, Quadrant.ROUTINE, view.state.generation)  # stale click
    with service.database() as db:
        mark = service._matrix_mark(db, item)
        row = db.execute('SELECT * FROM mail_items WHERE id=?', (item,)).fetchone()
        assert mark.quadrant == Quadrant.STRATEGIC and not mark.question
        assert _decision(row).action == Action.ASK and row['resolution'] is None
        assert db.execute('SELECT count(*) FROM artifacts').fetchone()[0] == 1


def test_autopilot_keeps_the_ten_confirmation_threshold_in_matrix(customer_dataset, config):
    inbox = read_inbox(customer_dataset / 'inbox.csv')
    calendar = next(mail for mail in inbox if mail.id == 'm046')
    service = Service(replace(config, dataset=customer_dataset, demo=True, mail_matrix=True), 'p01',
                      clock=lambda: inbox[-1].received.replace(tzinfo=UTC))
    service.profile = replace(service.profile, mail_priorities=('планерке',))
    with service.database() as db, db:
        proposal = service._propose_mail(calendar, service._triage(db).classify(calendar))
        autonomy = service._autonomy(db)
        for original in inbox[:9]:
            autonomy.record(proposal, original.id, Feedback.CONFIRMED, eligible=True)
    service.ingest(emails=[calendar])
    assert service.autonomy_rules()[0].confirmations == 9
    assert not service.pending_autonomy_reports()
    with service.database() as db, db:
        service._autonomy(db).record(proposal, inbox[9].id, Feedback.CONFIRMED, eligible=True)
    service._process_managed_mail()
    assert service.autonomy_rules()[0].automatic
    assert len(service.pending_autonomy_reports()) == 1
    assert len([line for line in MailFlow(service, GROUP, 3).summary().lines if line.review]) == 1


def test_telegram_board_and_queue_are_reused_across_demo_resets(customer_dataset, config, monkeypatch):
    settings = replace(config, dataset=customer_dataset, demo=True, mail_matrix=True)
    fake = FakeTelegram()

    async def request(_, *args, **kwargs):
        return await fake.request(*args, **kwargs)

    monkeypatch.setattr(HTTPXRequest, 'do_request', request)

    async def scenario():
        async with telegram.build_application(settings, AsyncMock()) as app:
            await fake.say(app, 3, '/reset_mail_demo')
            summary = fake.find('80 непрочитанных', 3, button='l:open:0:')
            summary_id = summary['message_id']
            assert len(fake.thread_messages(3)) == 1
            await fake.press(app, summary, 'l:show:routine:')
            assert 'Подтвердите участие в планёрке' in fake.messages[summary_id]['text']
            await fake.press(app, fake.messages[summary_id], 'l:hide:')
            assert 'Подтвердите участие в планёрке' not in fake.messages[summary_id]['text']
            await fake.press(app, summary, 'l:open:0:')
            first = fake.find('Важное · не срочное', 3, button='m:edit:')
            queue_id = first['message_id']
            await fake.press(app, first, 'm:edit:')
            await fake.say(app, 3, 'Здравствуйте! Уточняю срок запуска.', reply=fake.messages[queue_id])
            revised = fake.find('версия 2', 3, button='m:approve:')
            assert revised['message_id'] == queue_id
            await fake.press(app, summary, 'l:open:5:')
            question = fake.find('Это письмо важное? Срочное?', 3, button='l:class:')
            assert sum(button['callback_data'].startswith('l:class:') for row in question['reply_markup']['inline_keyboard']
                       for button in row) == 4
            await fake.press(app, question, 'l:class:')
            assert 'Вопросов ко мне 17' in fake.messages[summary_id]['text']

            # Сброс демо убирает старое табло и очередь и ставит свежее табло внизу темы.
            for _ in range(2):
                await fake.say(app, 3, '/reset_mail_demo')
                board = fake.find('80 непрочитанных', 3, button='l:open:0:')
                assert board['message_id'] not in (summary_id, queue_id)
                assert len(fake.thread_messages(3)) == 1
                summary_id = board['message_id']
                await fake.press(app, board, 'l:open:0:')
                current = fake.find('Важное · не срочное', 3, button='m:edit:')
                assert current['message_id'] != queue_id
                queue_id = current['message_id']
            assert len(fake.thread_messages(3)) == 2

    run_async(scenario())
    service = Service(settings, 'p01')
    with service.database() as db:
        assert db.execute('SELECT count(*) FROM mail_items').fetchone()[0] == 80
        assert db.execute("SELECT count(*) FROM artifacts WHERE kind='matrix_reply'").fetchone()[0] == 1
    assert sum(Counter(line.lane for line in MailFlow(service, GROUP, 3).summary().lines).values()) == 80
