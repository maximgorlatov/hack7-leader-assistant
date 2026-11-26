from __future__ import annotations

import json
from dataclasses import replace
from email import policy
from email.parser import BytesParser
from unittest.mock import AsyncMock

import pytest
from telegram.request import HTTPXRequest

from assistant import bot as telegram
from assistant.autonomy import DecisionKey, Feedback, MailDecision
from assistant.delivery import MailTransport
from assistant.providers import ProviderError
from assistant.service import Service
from test_integrations import run_async
from test_leader_day import DAY, GROUP, OWNER, FakeTelegram, config, mail, populate_mail

PRIVATE = {'id': OWNER, 'type': 'private'}


def setup_card(config, monkeypatch, *, private=False, provider=None):
    api = FakeTelegram()

    async def request(_request, *args, **kwargs):
        return await api.request(*args, **kwargs)

    monkeypatch.setattr(HTTPXRequest, 'do_request', request)
    monkeypatch.setattr(telegram, 'Service', lambda settings, profile: Service(settings, profile, clock=lambda: DAY))
    monkeypatch.setattr(telegram, 'chat_providers', lambda _: (provider,) if provider else ())
    service = Service(config, 'p01', clock=lambda: DAY)
    original = mail(1, subject='Отпуск <HR>', category='кадры', body='Прошу согласовать отпуск & замену.')
    populate_mail(config, [original])
    service.ingest()
    stt = AsyncMock(return_value='добавь Ольгу в копию')
    app = telegram.build_application(config, stt)
    chat = OWNER if private else telegram.Destination(GROUP, 3)
    return app, api, service, original, chat, stt


def queued(service, kind):
    with service.database() as db:
        return [BytesParser(policy=policy.default).parsebytes(row[0])
                for row in db.execute('SELECT content FROM artifacts WHERE kind=?', (kind,))]


@pytest.mark.parametrize('private', [False, True], ids=['topic', 'private'])
def test_revise_text_voice_and_ready_reply_then_send_exactly_once(config, monkeypatch, private):
    completed = 'Сверю замену в пятницу.\n\nСпасибо!  '
    requests = []

    class Claude:
        def respond(self, prompt):
            data = json.loads(prompt.splitlines()[-1])
            requests.append(data)
            if data['правка'] == 'срок до пятницы':
                return json.dumps({'text': 'Согласую замену до пятницы.'})
            if data['правка'] == 'добавь Ольгу в копию':
                return json.dumps({'text': data['черновик'], 'add_cc': ['Ольга']})
            assert data['правка'] == completed
            return '{"verbatim": true}'

    app, api, service, original, chat, stt = setup_card(config, monkeypatch, private=private, provider=Claude())
    thread, incoming_chat = (None, PRIVATE) if private else (3, None)

    async def scenario():
        async with app:
            await telegram.send_pending_mail(app.bot, chat, service)
            first = api.find('Отпуск <HR>', thread, button='m:approve:')
            card_id = first['message_id']
            assert 'Руководитель e-commerce' in first['text']
            initial, = [params for method, params in api.calls if method == 'sendMessage']
            assert '<blockquote expandable>Прошу согласовать отпуск &amp; замену.</blockquote>' in initial['text']
            assert initial.get('message_thread_id') == thread

            await api.press(app, first, 'm:edit:')
            editing = api.messages[card_id]
            assert 'Напиши или скажи голосом' in editing['text']
            await api.say(app, thread, 'срок до пятницы', chat=incoming_chat)
            v2 = api.messages[card_id]
            assert 'версия 2, по твоей правке «срок до пятницы»' in v2['text']
            assert 'Согласую замену до пятницы.' in v2['text']

            await api.press(app, v2, 'm:edit:')
            await api.say(app, thread, '', chat=incoming_chat, reply=api.messages[card_id], voice=True)
            stt.assert_awaited_once_with(b'fixture voice')
            v3 = api.messages[card_id]
            assert 'версия 3' in v3['text'] and 'Копия: p02@company.example' in v3['text']

            await api.press(app, v3, 'm:edit:')
            await api.say(app, thread, completed, chat=incoming_chat)
            v4 = api.messages[card_id]
            assert 'версия 4, по твоей правке «готовый текст»' in v4['text']
            assert completed in v4['text']
            await api.press(app, first, 'm:approve:')
            assert not queued(service, 'mail_reply')
            await api.press(app, v4, 'm:approve:')
            sent = api.messages[card_id]
            assert sent['text'].startswith('✅ Отправлено')
            assert sent['text'].count('Запомнить так отвечать на такие письма?') == 1
            await api.press(app, sent, 'm:yes:')
            assert not api.messages[card_id].get('reply_markup')
            await api.press(app, v4, 'm:approve:')
            assert 'Запомнить' not in api.messages[card_id]['text']
            assert len([params for method, params in api.calls if method == 'sendMessage']) == 1
            assert {params['message_id'] for method, params in api.calls if method == 'editMessageText'} == {card_id}

    run_async(scenario())
    assert requests[1]['черновик'] == 'Согласую замену до пятницы.'
    message, = queued(service, 'mail_reply')
    assert message['To'] == original.from_email
    assert message['Cc'] == 'p02@company.example'
    assert message.get_content().removesuffix('\r\n').replace('\r\n', '\n') == completed

    sent = []

    class SMTP:
        def __init__(self, **_):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def send_message(self, message, *, from_addr, to_addrs):
            sent.append((str(message['To']), str(message['Cc']), to_addrs[0]))

    monkeypatch.setattr('assistant.delivery.smtplib.SMTP_SSL', SMTP)
    transport = MailTransport('fake.test', 465, 'assistant@example.org', '', '',
                              {original.from_email: 'to@example.org', 'p02@company.example': 'cc@example.org'})
    with service.database() as db:
        transport.flush(db)
        transport.flush(db)
    assert sent == [('to@example.org', 'cc@example.org', address)
                    for address in ('to@example.org', 'cc@example.org')]


def test_claude_failure_leaves_draft_and_accepts_plain_verbatim(config, monkeypatch):
    class FailingClaude:
        def respond(self, _):
            raise ProviderError('fixture')

    app, api, service, _, chat, _ = setup_card(config, monkeypatch, provider=FailingClaude())

    async def scenario():
        async with app:
            await telegram.send_pending_mail(app.bot, chat, service)
            first = api.find('Отпуск <HR>', 3)
            card_id = first['message_id']
            await api.press(app, first, 'm:edit:')
            await api.say(app, 3, 'мягче')
            failed = api.messages[card_id]
            assert 'Claude сейчас недоступен' in failed['text']
            assert service.mail_card(1).response.revision == 1
            ready = 'Сверю замену в среду. Вернусь с решением.'
            await api.say(app, 3, ready, reply=failed)
            assert service.mail_card(1).response.text == ready
            assert 'версия 2' in api.messages[card_id]['text']
            assert len(api.messages) == 1

    run_async(scenario())


def test_picks_assignee_and_sends_only_after_confirming_preview(config, monkeypatch):
    app, api, service, _, chat, _ = setup_card(config, monkeypatch)

    async def scenario():
        async with app:
            await telegram.send_pending_mail(app.bot, chat, service)
            first = api.find('Отпуск <HR>', 3)
            card_id = first['message_id']
            await api.press(app, first, 'm:delegate:')
            choices = api.messages[card_id]
            keyboard = [button for row in choices['reply_markup']['inline_keyboard'] for button in row]
            assert len([b for b in keyboard if b['callback_data'].startswith('m:pick:')]) == 4
            assert any(b['text'] == 'Другой (напишу)' for b in keyboard)
            selected = next(b for b in keyboard if b['callback_data'].startswith('m:pick:'))
            await api.press(app, choices, selected['callback_data'])
            selected_card = api.messages[card_id]
            assert selected['text'] in selected_card['text'] and 'Поручение (версия 2' in selected_card['text']
            assert not queued(service, 'approved_assignment')
            preview = service.mail_card(1).response.text
            await api.press(app, selected_card, 'm:approve:')
            assert api.messages[card_id]['text'].startswith('👉 Поручено')
            message, = queued(service, 'approved_assignment')
            assert message.get_content().removesuffix('\r\n').replace('\r\n', '\n') == preview
            assert len(api.messages) == 1

    run_async(scenario())


def test_edit_preserves_trust_and_remembered_draft_gets_one_control_card(config):
    service = Service(replace(config, demo=True), 'p01', clock=lambda: DAY)
    original = mail(1, subject='Дашборд продаж обновлён', category='отчёт', body='Показатели за понедельник.')
    proposal = MailDecision(DecisionKey('reply', 'internal:отчет'), 'Спасибо, увидел.')
    for i in range(service.profile.autonomy_threshold):
        old = replace(original, id=f'old-{i}', body=f'Показатели за день {i}.')
        service.record_mail_feedback(old, (proposal,), Feedback.CONFIRMED)
    service.ingest(emails=[original], reserve_telegram=True, demo_proposals={original.id: proposal})

    updated = 'Спасибо. Уточни, пожалуйста, причины отклонения.'
    service.revise_mail_card(1, 1, updated, 'попроси объяснить отклонение')
    service.finish_mail_card(1, 2)
    service.remember_mail_card(1, 2, True)
    trust, = service.autonomy_rules()
    assert trust.confirmations == service.profile.autonomy_threshold and trust.review_required

    next_mail = [replace(original, id=f'next-{i}', body=f'Пришёл отчёт {i}.') for i in range(2)]
    service.ingest(emails=next_mail, demo_proposals={email.id: proposal for email in next_mail})
    only, = service.telegram_mail_actions()
    control = service.mail_card(only[0])
    service.mark_telegram_sent(f'mail:{control.item}')
    assert control.review and control.response.text == updated
    assert not service.telegram_mail_actions()
    service.finish_mail_card(control.item, 1)
    assert service.autonomy_rules()[0].automatic
