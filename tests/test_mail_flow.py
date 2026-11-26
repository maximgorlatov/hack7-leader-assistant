from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock

from telegram.request import HTTPXRequest

from assistant import bot as telegram
from assistant.mail_flow import MailFlow
from assistant.service import Service

from test_integrations import run_async
from test_leader_day import DAY, GROUP, OWNER, FakeTelegram, config, mail, populate_mail


def test_queue_sorts_urgent_vip_then_time_and_returns_at_1500(config):
    now = DAY.replace(hour=14)
    service = Service(config, 'p01', clock=lambda: now)
    emails = [
        mail(1, received=DAY - timedelta(hours=3), subject='Оффер', category='кадры'),
        mail(2, received=DAY - timedelta(hours=2), subject='Договор для VIP', category='внешние',
             sender_role='ключевой клиент', from_email='vip@customer.example'),
        mail(3, received=DAY - timedelta(minutes=20), subject='Нужно согласовать сегодня', category='бюджет'),
        mail(4, received=DAY - timedelta(hours=1), subject='Внешнее обязательство', category='внешние'),
    ]
    service.ingest(emails=emails)
    flow = MailFlow(service, GROUP, 3)
    current = flow.view()
    assert current.cards[0].mail.id == 'row-3'
    current = flow.view('skip', current.state.generation)
    assert current.cards[0].mail.id == 'row-2'
    current = flow.view('later', current.state.generation)
    assert current.cards[0].mail.id == 'row-1'
    assert any(line.section == 'later' and '15:00' in line.text for line in flow.summary().lines)
    current = flow.view('skip', current.state.generation)
    assert current.cards[0].mail.id == 'row-4'
    service.finish_mail_card(current.cards[0].item, 1, skip=True)
    current = flow.view()
    assert current.cards[0].mail.id == 'row-3'
    assert current.state.position == 2
    now = now.replace(hour=15)
    service.finish_mail_card(current.cards[0].item, 1, skip=True)
    current = flow.view()
    assert current.cards[0].mail.id == 'row-2'
    assert not any(line.section == 'later' for line in flow.summary().lines)
    # After 15:00 "Позже" targets the following day in the profile timezone.
    flow.view('later', current.state.generation)
    with service.database() as db:
        assert db.execute('SELECT deferred_until FROM mail_queue_order WHERE item=?',
                          (current.cards[0].item,)).fetchone()[0].startswith('2026-12-09T15:00')


def test_forum_reuses_messages_batches_and_only_pushes_urgent(config, monkeypatch):
    fake = FakeTelegram()
    now = DAY
    settings = replace(config, meeting_output=None)
    workspace = telegram.Workspace.load(settings.topics)
    workspace.plan_path = settings.state / 'plan.json'
    monkeypatch.setattr(telegram, 'Service', lambda settings, profile, **_: Service(settings, profile, clock=lambda: now))

    async def request(_, *args, **kwargs):
        return await fake.request(*args, **kwargs)

    monkeypatch.setattr(HTTPXRequest, 'do_request', request)
    leave = [mail(i, subject=f'Согласование отпуска {i}', body=f'Прошу согласовать отпуск на июль, вариант {i}.',
                  category='кадры') for i in range(10, 14)]
    ordinary = mail(14, subject='Запрос по смете', category='бюджет')
    later = mail(15, subject='Выступление на конференции', category='внешние')
    urgent = mail(16, subject='Срочно: договор', category='внешние')
    digest = [mail(i, subject=f'Сводный отчёт {i}', body='План и факт за месяц.', category='отчёт')
              for i in range(100, 165)]

    async def tick(app):
        await telegram.tick_chat(app.bot, settings, OWNER, 'p01', now, workspace=workspace)

    async def scenario():
        populate_mail(settings, [*leave, ordinary, *digest])
        async with telegram.build_application(settings, AsyncMock()) as app:
            await tick(app)
            summary = fake.find('Сегодня 70 писем', 3, button='l:open:')
            summary_id = summary['message_id']
            assert len(fake.thread_messages(3)) == 1
            await fake.press(app, summary, 'l:show:digest:')
            assert 'Сводный отчёт 100' in fake.messages[summary_id]['text']
            await fake.press(app, fake.messages[summary_id], 'l:page:')
            assert 'Сводный отчёт 112' in fake.messages[summary_id]['text']
            await fake.press(app, fake.messages[summary_id], 'l:hide:')
            await fake.press(app, fake.messages[summary_id], 'l:open:')
            batch = fake.find('4 похожих', 3, button='l:approve:')
            queue_id = batch['message_id']
            assert all(item.subject in batch['text'] for item in leave)
            await fake.press(app, batch, 'l:approve:')
            active = fake.messages[queue_id]
            assert '5 из 5' in active['text'] and ordinary.subject in active['text']
            await fake.press(app, batch, 'l:approve:')  # stale callback
            assert fake.messages[queue_id] == active

            populate_mail(settings, [*leave, ordinary, later, *digest])
            await tick(app)
            assert len(fake.thread_messages(3)) == 2
            assert 'ждут тебя 2' in fake.messages[summary_id]['text']
            assert fake.messages[queue_id] == active
            populate_mail(settings, [*leave, ordinary, later, urgent, *digest])
            await tick(app)
            await tick(app)
            pushes = [item for item in fake.thread_messages(3) if 'Срочное письмо' in item['text']]
            assert len(pushes) == 1 and urgent.subject in pushes[0]['text']
            await fake.press(app, active, 'm:reject:')
            assert urgent.subject in fake.messages[queue_id]['text']
            assert len(fake.thread_messages(3)) == 3

    run_async(scenario())
    with Service(settings, 'p01').database() as db:
        assert db.execute("SELECT count(*) FROM artifacts WHERE kind='mail_reply'").fetchone()[0] == 4


def test_split_batch_keeps_single_cards_and_different_actions_apart(config):
    service = Service(config, 'p01', clock=lambda: DAY)
    emails = [mail(i, subject=f'Согласование отпуска {i}', body=f'Прошу согласовать отпуск {i}.',
                   category='кадры') for i in range(10, 13)]
    service.ingest(emails=[*emails, mail(14, subject='Согласование платежа', category='бюджет')])
    flow = MailFlow(service, GROUP, 3)
    batch = flow.view()
    assert [card.mail.id for card in batch.cards] == [item.id for item in emails]
    current = flow.view('single', batch.state.generation)
    assert len(current.cards) == 1
    for email in emails:
        card, = current.cards
        assert card.mail.id == email.id
        service.finish_mail_card(card.item, 1, skip=True)
        current = flow.view()
    assert current.cards[0].mail.id == 'row-14'
