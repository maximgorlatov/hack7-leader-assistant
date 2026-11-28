from __future__ import annotations

import asyncio
import json
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from telegram import Update
from telegram.error import BadRequest
from telegram.ext import Application, ApplicationBuilder
from telegram.request import BaseRequest

from assistant.bot import build_application
from assistant.service import Service
from assistant.settings import Settings
from assistant.topics import Workspace
from seed_history import PreviewBot, copy_preview, seed

CHAT = -1000000000001
TODAY = date(2026, 12, 8)
LEADER = {'id': 123, 'first_name': 'Иван', 'is_bot': False}
BOT = {'id': 999, 'first_name': 'Помощник', 'username': 'fixture_bot', 'is_bot': True}
PLAN = 100


class FakeAPI(BaseRequest):
    read_timeout = 1

    def __init__(self):
        self.calls = []
        self.messages = {PLAN: self.message(PLAN, 2, 'Старый план')}
        self.reject_once = None

    @staticmethod
    def message(message_id, thread, text, user=BOT, **extra):
        return {'message_id': message_id, 'message_thread_id': thread, 'is_topic_message': True,
                'chat': {'id': CHAT, 'type': 'supergroup', 'title': 'Демо', 'is_forum': True},
                'date': 1, 'text': text, 'from': user, **extra}

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        api_method = url.rsplit('/', 1)[-1]
        params = request_data.parameters if request_data else {}
        self.calls.append((api_method, params))
        if api_method == self.reject_once:
            self.reject_once = None
            payload = {'ok': False, 'error_code': 400, 'description': 'Bad Request: fixture rejection'}
            return 400, json.dumps(payload).encode()
        if api_method == 'getMe':
            result = BOT
        elif api_method == 'sendMessage':
            message_id = 1000 + len(self.calls)
            result = self.message(message_id, params['message_thread_id'], params['text'])
            if params.get('reply_markup') and 'inline_keyboard' in params['reply_markup']:
                result['reply_markup'] = params['reply_markup']
            self.messages[message_id] = result
        elif api_method in ('editMessageText', 'editMessageReplyMarkup'):
            result = self.messages[params['message_id']]
            result.pop('reply_markup', None)
            if params.get('reply_markup'):
                result['reply_markup'] = params['reply_markup']
            if 'text' in params:
                result['text'] = params['text']
        elif api_method == 'deleteMessage':
            self.messages.pop(params['message_id'], None)
            result = True
        elif api_method in ('answerCallbackQuery', 'sendChatAction', 'pinChatMessage', 'unpinChatMessage'):
            result = True
        else:
            raise AssertionError(f'Unexpected Bot API call {api_method}')
        return 200, json.dumps({'ok': True, 'result': result}).encode()


def run_async(coroutine):
    # This sandbox may block the event loop's self-pipe.
    with asyncio.Runner() as runner:
        loop = runner.get_loop()

        def wake():
            loop.call_later(.01, wake)

        wake()
        return runner.run(coroutine)


@pytest.fixture
def configured(customer_dataset, tmp_path, monkeypatch):
    monkeypatch.setattr('assistant.service._now', lambda: datetime(2026, 12, 8, 9, tzinfo=UTC))
    state = tmp_path / 'demo'
    state.mkdir()
    (state / 'active-run').write_text('run-0123456789ab')
    env = tmp_path / '.env'
    env.write_text('TELEGRAM_BOT_TOKEN=12345:fixture\nTELEGRAM_CHATS={"123":"p01"}\n', encoding='utf-8')
    topics = tmp_path / 'topics_group.json'
    topics.write_bytes(Path('topics_group.example.json').read_bytes())
    settings = Settings(env_file=env, state=state, dataset=customer_dataset, topics=topics, topic_owner=123, demo=True, managed_mail=True)
    workspace = Workspace.load(topics)
    workspace.plan_path.parent.mkdir()
    snapshot = Workspace(CHAT, workspace.threads, PLAN, 'Старый план', True).snapshot()
    workspace.plan_path.write_text(json.dumps(snapshot), encoding='utf-8')
    api = FakeAPI()
    monkeypatch.setattr(Application, 'builder', lambda: ApplicationBuilder().request(api).get_updates_request(api))
    return settings, workspace, api


def buttons(message):
    return {button['callback_data'].split(':')[1]: button['callback_data']
            for row in message.get('reply_markup', {}).get('inline_keyboard', []) for button in row}


@pytest.mark.parametrize('task_action', ['move', 'take'])
def test_seed_topics_and_real_callback_dispatch(configured, tmp_path, task_action):
    settings, workspace, api = configured
    service = Service(settings, 'p01')
    service.plan()
    app = build_application(settings)

    async def click(message, operation):
        payload = {'update_id': len(api.calls), 'callback_query': {
            'id': str(len(api.calls)), 'from': LEADER, 'chat_instance': 'group',
            'message': message, 'data': (buttons(message)[operation] if ':' not in operation else next(
                button['callback_data'] for row in message['reply_markup']['inline_keyboard'] for button in row
                if button['callback_data'].startswith(f'l:{operation}:')
            )),
        }}
        await app.process_update(Update.de_json(payload, app.bot))

    async def answer(text, thread, card=None):
        if card is None:
            prompt = next(item for name, item in reversed(api.calls) if name == 'sendMessage')
            assert not prompt.get('reply_markup')
            card = api.messages[max(api.messages)]
        response = api.message(9999, thread, text, LEADER, reply_to_message=card)
        await app.process_update(Update.de_json({'update_id': len(api.calls), 'message': response}, app.bot))

    async def scenario():
        async with app:
            await seed(settings, workspace, 'p01', app.bot, tmp_path / 'history')
            before = list(api.calls)
            await seed(settings, workspace, 'p01', app.bot, tmp_path / 'another-scratch')
            assert api.calls == before
            sent = [params for method, params in before if method == 'sendMessage']
            assert all(item['chat_id'] == CHAT for item in sent)
            history = [item for item in sent if item['text'].startswith('🕘 7 декабря\n')]
            assert Counter(item['message_thread_id'] for item in history) == {2: 1, 3: 1, 4: 1, 5: 6, 6: 4}
            assert not any(item.get('reply_markup') for item in history)
            mail_history, = [item for item in history if item['message_thread_id'] == 3]
            assert mail_history['text'].count('Ответ подготовлен') == 2
            assert 'Ответил' in mail_history['text'] and 'Перенос встречи по e-com' in mail_history['text']
            assert any(all(address in item['text'] for address in ('p04@company.example', 'p03@company.example'))
                       for item in history if item['message_thread_id'] == 4)
            assert any('Эскалация' in item['text'] for item in history)
            assert [params['message_id'] for method, params in before if method == 'editMessageText'] == [PLAN]
            assert '8 декабря' in api.messages[PLAN]['text']
            assert 'Приглашение спикером' not in api.messages[PLAN]['text']
            assert not (settings.state / 'p01').exists()
            assert not service.pending_autonomy_reports()
            assert not service.drafts(unannounced=True)
            assert not service.telegram_mail_actions()

            today = [item for item in api.messages.values() if not item['text'].startswith('🕘') and
                     item['message_id'] != PLAN]
            assert Counter(item['message_thread_id'] for item in today) == {3: 1, 4: 1, 5: 1, 6: 1}

            def containing(text):
                return next(item for item in today if text in item['text'])

            summary, = (item for item in today if item['message_thread_id'] == 3)
            await click(summary, 'show:auto')
            await click(summary, 'review')
            await click(summary, 'open')
            card, = [item for item in api.messages.values()
                     if item['message_thread_id'] == 3 and 'skip' in buttons(item)]
            seen = set()
            while not card['text'].startswith('Очередь разобрана.'):
                assert {'approve', 'reject', 'delegate', 'edit'} <= buttons(card).keys()
                text = card['text']
                if 'Контрольный вопрос после правки' in text:
                    seen.add('check')
                    await click(card, 'approve')
                elif '<b>Перераспределение бюджета Q1' in text:
                    seen.add('budget')
                    await click(card, 'reject')
                elif 'Отпуск сотрудника сервиса' in text:
                    seen.add('leave')
                    await click(card, 'approve')
                elif '<b>Сроки запуска интеграции' in text:
                    seen.add('client')
                    await click(card, 'delegate')
                    await click(card, 'other')
                    await answer('Мария Лебедева', 3, card)
                    await click(card, 'approve')
                elif 'Подготовить тезисы к совету' in text:
                    seen.add('slides')
                    await click(card, 'edit')
                    await answer('Здравствуйте! Сверю с коммерческим директором.', 3, card)
                    assert 'версия 2' in card['text']
                    await click(card, 'approve')
                else:
                    pytest.fail(f'Неожиданная карточка {text}')
                assert len([item for item in api.messages.values() if item['message_thread_id'] == 3]) == 3
            assert seen == {'check', 'budget', 'leave', 'client', 'slides'}
            while 'no' in buttons(card):
                await click(card, 'no')
            await click(containing('Протокол на утверждение'), 'edit')
            await answer('Сверить обоснование переноса бюджета Q1 => Сверить расчёт переноса бюджета Q1', 4)
            edited = api.messages[max(api.messages)]
            assert 'Сверить расчёт переноса бюджета Q1' in edited['text']
            await click(edited, 'approve')
            overdue = containing('Просрочено')
            task_id = buttons(overdue)['remind'].split(':')[2]
            await click(overdue, 'remind')
            await click(overdue, 'remind')
            await click(overdue, task_action)
            if task_action == 'move':
                await answer('2026-12-10', 5)
            with service.registry() as registry:
                task = next(task for task in registry.assignments(TODAY) if task.id == task_id)
            if task_action == 'move':
                assert task.deadline[0].isoformat() == '2026-12-10' and task.owner == 'Анна Волкова'
            else:
                assert task.owner == 'Иван Петров'
            assert not buttons(overdue)
            with service.database() as db:
                resolutions = dict(db.execute('SELECT source_id, resolution FROM mail_items'))
                assert resolutions['m020'] == 'approved_proposal'
                assert resolutions['m025'] == 'autonomous'
                assert resolutions['m018'] == 'reject'
                assert resolutions['m023'] == 'delegate'
                assert resolutions['m027'] == 'reply'
                assert db.execute("SELECT count(*) FROM artifacts WHERE kind='mail_reply'").fetchone()[0] == 2
                assert db.execute("SELECT count(*) FROM artifacts WHERE key LIKE 'overdue:%:remind:%'").fetchone()[0] == 1
                assert db.execute("SELECT status FROM drafts WHERE source LIKE '%:committee'").fetchone()[0] == 'approved'
            assert any(rule.review_required and rule.key.subject == 'доступы' for rule in service.autonomy_rules())
            assert [method for method, _ in api.calls].count('answerCallbackQuery') == 17

    run_async(scenario())


def test_retry_reuses_already_sent_messages(configured, tmp_path):
    settings, workspace, api = configured

    async def scenario():
        async with build_application(settings) as app:
            api.reject_once = 'editMessageText'
            with pytest.raises(BadRequest):
                await seed(settings, workspace, 'p01', app.bot, tmp_path / 'history1')
            delivered = [params['text'] for method, params in api.calls if method == 'sendMessage']
            await seed(settings, workspace, 'p01', app.bot, tmp_path / 'history2')
            assert [params['text'] for method, params in api.calls if method == 'sendMessage'][:-1] == delivered
            assert sum('Ваш помощник' in params['text']
                       for method, params in api.calls if method == 'sendMessage') == 1

    run_async(scenario())


def test_preview_uses_copy_and_refuses_missing_real_plan(configured, tmp_path):
    settings, workspace, api = configured
    original = Service(settings, 'p01')
    with original.database() as db:
        before = db.execute('SELECT count(*) FROM mail_items').fetchone()[0]
    snapshot = tmp_path / 'preview'
    snapshot.mkdir()
    copied, preview = copy_preview(settings, 'p01', workspace, snapshot)

    async def scenario():
        async with build_application(settings) as app:
            await seed(copied, preview, 'p01', app.bot, snapshot / 'history')
            assert json.loads(workspace.plan_path.read_text())['plan_text'] == 'Старый план'
            workspace.plan_path.unlink()
            before = list(api.calls)
            with pytest.raises(ValueError, match='закреплённого плана'):
                await seed(settings, workspace, 'p01', app.bot, tmp_path / 'history')
            assert api.calls == before

    run_async(scenario())
    with original.database() as db:
        assert db.execute('SELECT count(*) FROM mail_items').fetchone()[0] == before
    assert not list(workspace.plan_path.parent.glob('seed-history-*.json'))


def test_seed_uses_moscow_date_and_rebases_the_entire_scenario(configured, tmp_path, monkeypatch, capsys):
    settings, workspace, _ = configured
    monkeypatch.setattr('assistant.service._now', lambda: datetime(2026, 11, 26, 21, 5, tzinfo=UTC))
    service = Service(settings, 'p01')
    assert service.today() == date(2026, 11, 27)
    plan, _ = service.plan()
    assert any(event.title == 'Комитет коммерческого директора' for event in plan.meetings)
    assert {task.due for task in plan.leader_tasks} == {date(2026, 12, 2), date(2026, 12, 15)}
    assert 'на субботу' in next(email.subject for email in service.inbox() if email.id == 'm008')

    preview, workspace = copy_preview(settings, 'p01', workspace, tmp_path / 'preview')
    run_async(seed(preview, workspace, 'p01', PreviewBot(2), tmp_path / 'history'))
    output = capsys.readouterr().out
    assert '🕘 26 ноября' in output and 'План на пятницу, 27 ноября' in output
    assert '7 декабря' not in output and '8 декабря' not in output
    draft, = Service(preview, 'p01').drafts()
    assert 'срок: 2026-11-27' in draft.body and 'срок: 2026-11-28' in draft.body


def test_every_button_after_seed_answers(configured, tmp_path, caplog):
    """Обходчик по засеянной истории: поручения, просрочки, план, почта. Ни одна кнопка не ломается."""
    import logging
    settings, workspace, api = configured
    Service(settings, 'p01').plan()
    app = build_application(settings)
    pressed = []

    async def scenario():
        async with app:
            await seed(settings, workspace, 'p01', app.bot, tmp_path / 'history')
            seen = set()
            for _ in range(5):
                fresh = [(message_id, item['callback_data']) for message_id, message in list(api.messages.items())
                         for row in message.get('reply_markup', {}).get('inline_keyboard', ())
                         for item in row if item.get('callback_data')]
                fresh = [pair for pair in fresh if pair not in seen]
                if not fresh:
                    break
                for message_id, data in fresh:
                    seen.add((message_id, data))
                    message = api.messages.get(message_id)
                    current = {item.get('callback_data') for row in (message or {}).get('reply_markup', {})
                               .get('inline_keyboard', ()) for item in row}
                    if data not in current or len(pressed) >= 400:
                        continue
                    payload = {'update_id': len(api.calls), 'callback_query': {
                        'id': str(len(api.calls)), 'from': LEADER, 'chat_instance': 'group',
                        'message': message, 'data': data}}
                    await app.process_update(Update.de_json(payload, app.bot))
                    pressed.append(data)

    with caplog.at_level(logging.ERROR):
        run_async(scenario())
    kinds = sorted({':'.join(data.split(':')[:2]) for data in pressed})
    broken = [m['text'][:120] for m in api.messages.values() if 'Действие прервалось' in (m.get('text') or '')]
    errors = [r.getMessage()[:200] for r in caplog.records if r.levelno >= logging.ERROR]
    print('нажато', len(pressed), kinds)
    assert not broken, broken
    assert not errors, errors
    assert len(kinds) >= 8, kinds
