import asyncio
import io
import json
import wave
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from telegram.request import HTTPXRequest

from test_integrations import run_async

from assistant import bot
from assistant.meeting import Turn
from assistant.meeting_assignments import MeetingAssignments
from assistant.meeting_promises import CLOSING_REPLY
from assistant.meeting_services import SAMPLE_RATE, Segment
from assistant.models import DATASET
from assistant.service import Service
from assistant.settings import Settings
from assistant.topics import Event, Workspace
from tools.live_rehearsal import (
    DM, PHRASES, TEAM, Driver, RehearsalError, RehearsalRequest, assess_meeting, make_host_wav,
)

OWNER, GROUP = 101, -100100
NOW = datetime(2026, 11, 27, 15, tzinfo=ZoneInfo('Europe/Moscow'))
BOT = {'id': 500, 'is_bot': True, 'first_name': 'Assistant', 'username': 'assistant_test_bot'}


def test_host_wav_and_turn_measurements(tmp_path):
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as wav:
        wav.setparams((1, 2, SAMPLE_RATE, 0, 'NONE', 'not compressed'))
        wav.writeframes(b'\x11\x22' * SAMPLE_RATE)
    path = tmp_path / 'host.wav'
    cues = make_host_wav(path, [buffer.getvalue()] * len(PHRASES), 16)
    assert cues[0]['start'] == 1
    assert cues[-1]['start'] - cues[-2]['end'] == 16
    with wave.open(str(path), 'rb') as wav:
        wav.setpos(round(cues[-1]['start'] * SAMPLE_RATE) - 1)
        assert wav.readframes(2) == b'\x00\x00\x11\x22'
        assert wav.getnframes() == round((cues[-1]['end'] + 1) * SAMPLE_RATE)

    turns = [{'kind': 'dialog', 'question': PHRASES[-2], 'answer': 'Сравним обе модели.', 'audio_end': 12},
             {'kind': 'close', 'answer': CLOSING_REPLY, 'question_start': 14}]
    transcript = {'error': None, 'segments': [{'speaker': 0, 'text': ' '.join(PHRASES)}]}
    assess_meeting(turns, transcript)
    turns[0]['answer'] = 'Повторите, пожалуйста.'
    with pytest.raises(RehearsalError, match='темы обсуждения'):
        assess_meeting(turns, transcript)

    turn = Turn()
    phrase = 'Агент Ивана, всё подтверждаете?'
    turn.final(Segment(0, 1, 3, phrase))
    turn.final(Segment(0, 1, 3, phrase))
    turn.final(Segment(0, 10, 12, phrase))
    assert len(turn.pending) == len(turn.requests) == 2


def test_rehearsal_routes_real_update_shapes_and_scopes_cleanup(tmp_path, monkeypatch):
    env = tmp_path / 'test.env'
    env.write_text('TELEGRAM_BOT_TOKEN=12345:fixture\nTELEGRAM_CHATS={"101":"p01"}\n', encoding='utf-8')
    settings = Settings(env_file=env, profiles=Path('profiles'), dataset=DATASET,
                        state=tmp_path / 'demo', meeting_output=tmp_path / 'recordings',
                        topic_owner=OWNER, demo=True, managed_mail=True, mail_matrix=True)
    monkeypatch.setattr('assistant.service._now', lambda: NOW)
    workspace = Workspace(GROUP, {'mail': 3, 'meetings': 4, 'day_plan': 2, 'tasks': 5, 'assistant': 6, 'team': TEAM})
    service = Service(settings, 'p01')
    flow = MeetingAssignments(service)
    flow.bind(flow.invite('p03')[1].removeprefix('voice_'), DM)
    other = service.stage_protocol('existing', '# Другой протокол\nСверили сроки.', NOW - timedelta(seconds=10), (),
                                   leader_absent=True)
    staged = service.stage_protocol('meeting-wrapup:example', '# Внедрение ИИ-агентов\nЗапустить пилот.',
                                    NOW - timedelta(seconds=5), (), leader_absent=True)
    calls, messages = [], {}

    async def request(_, url, method, request_data=None, **kwargs):
        action = url.rsplit('/', 1)[-1]
        data = request_data.parameters if request_data else {}
        calls.append((action, data))
        result = True
        if action == 'getMe':
            result = BOT
        elif action in ('sendMessage', 'editMessageText', 'editMessageReplyMarkup'):
            identifier = data.get('message_id', len(calls))
            chat = int(data['chat_id'])
            result = dict(messages.get((chat, identifier), {'message_id': identifier, 'date': 1, 'from': BOT,
                          'chat': {'id': chat, 'type': 'supergroup' if chat == GROUP else 'private'}}))
            if 'message_thread_id' in data:
                result.update(message_thread_id=data['message_thread_id'], is_topic_message=True)
            if 'text' in data:
                result['text'] = bot.telegram_visible_text(data['text']) if data.get('parse_mode') == 'HTML' else data['text']
            markup = data.get('reply_markup') or {}
            result['reply_markup'] = markup if 'inline_keyboard' in markup else None
            messages[(chat, identifier)] = result
        elif action == 'deleteMessage':
            if messages.pop((int(data['chat_id']), data['message_id']), None) is None:
                # Как настоящий Telegram: повторное удаление — 400 «message to delete not found».
                return 400, json.dumps({'ok': False, 'error_code': 400,
                                        'description': 'Bad Request: message to delete not found'}).encode()
        elif action not in ('pinChatMessage',):
            pytest.fail(f'Unexpected Bot API call {action}')
        return 200, json.dumps({'ok': True, 'result': result}).encode()

    monkeypatch.setattr(HTTPXRequest, 'do_request', request)

    async def scenario():
        async with bot.build_application(settings, polling=False, workspace=workspace) as publisher:
            await bot._publish_meetings(publisher.bot, service, OWNER, workspace)
            service.reset_demo_mail()
            board = await bot.publish_mail_flow(publisher.bot, workspace.destination(Event.MAIL_APPROVAL), service)
        outbox = service.directory / 'outbox'
        baseline_mail = {path.name: path.read_bytes() for path in outbox.iterdir()}
        driver = Driver(settings, workspace, service, RehearsalRequest('example'))
        assert driver.app.updater is None
        async with driver.app:
            assert driver.contacts() == {'p03': DM, 'p05': None, 'p12': None}
            prior = driver.draft_delivery(item=other.id)['messages']
            args = SimpleNamespace(skip_meeting=False, protocol=None, protocol_id=None, delivery_timeout=2)
            delivery = await driver.protocol({}, args, 'example')
            plan = await driver.assign({}, delivery)
            assert plan.start.hour == 11
            task = await driver.verify({}, plan)
            await driver.employee({}, task)
            await driver.review_mail({})
            assert any('Кому · Сергей Морозов' in item.get('text', '') for item in messages.values())
            assert any('Кому · Павел Егоров' in item.get('text', '') for item in messages.values())
            assert any('Партнёры ответили' in item.get('text', '') for (chat, _), item in messages.items() if chat == OWNER)
            await driver.cleanup({}, 'example', None)
            assert driver.contacts()['p03'] == DM
            assert driver.draft_delivery(item=staged.id) is None
            assert all((GROUP, identifier) in messages for identifier in prior)
            assert not list((service.directory / 'calendar').glob('*.ics'))
            assert {path.name: path.read_bytes() for path in outbox.iterdir()} == baseline_mail
            state = driver.flow.state()
            # Сброс почты ставит свежее табло внизу темы, старое убирает.
            assert (GROUP, state.summary) in messages and (state.summary == board or (GROUP, board) not in messages)
            assert '80 непрочитанных' in messages[(GROUP, state.summary)]['text']
            assert state.queue is None
            assert not flow.pending()
            with service.database() as db:
                assert not db.execute("SELECT 1 FROM followup_tasks WHERE task_id LIKE 'voice-task:%'").fetchone()
                assert not db.execute('SELECT 1 FROM voice_deliveries WHERE protocol=?', (staged.id,)).fetchone()

    run_async(asyncio.wait_for(scenario(), 12))
    assert not ({'getUpdates', 'answerCallbackQuery'} & {action for action, _ in calls})
