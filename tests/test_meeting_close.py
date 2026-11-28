import asyncio
import json
import wave
from dataclasses import replace
from contextlib import contextmanager
from threading import Event as ThreadEvent
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.request import HTTPXRequest

from assistant import bot, meeting
from assistant.delivery import MailTransport, queue_mail
from assistant.meeting_promises import confirms_meeting_close
from assistant.meeting_protocol import Meeting
from assistant.meeting_services import Segment
from assistant.service import Service
from assistant.settings import DEMO_DATASET
from assistant.topics import Event, Workspace
from test_integrations import run_async
from test_leader_day import FakeTelegram, config


def test_recording_closes_after_short_answer_and_protocol_overtakes_mail(config, monkeypatch):
    settings = replace(config, dataset=DEMO_DATASET, demo=True, mail_matrix=True)
    service = Service(settings, 'p01')
    service.reset_demo_mail()
    workspace = Workspace.load(settings.topics)
    room = Meeting('p01', 'Сверка', service.today().isoformat(), demo=True)
    question = 'Агент Ивана, всё подтверждаете?'
    assert confirms_meeting_close(question)
    assert confirms_meeting_close('агент ивана все подтверждаете')
    assert not confirms_meeting_close('Агент Ивана, подтверждаете скидку?')
    assert not confirms_meeting_close('Коллеги, всё подтверждаете?')
    fake = FakeTelegram()

    async def request(_, *args, **kwargs):
        return await fake.request(*args, **kwargs)

    monkeypatch.setattr(HTTPXRequest, 'do_request', request)
    monkeypatch.setattr(bot, 'send_plan', AsyncMock())
    monkeypatch.setattr(meeting, 'join_room', AsyncMock())
    monkeypatch.setattr(meeting, 'visible', AsyncMock(return_value=None))
    monkeypatch.setattr(meeting, 'leave_control', AsyncMock(return_value=SimpleNamespace(click=AsyncMock())))
    monkeypatch.setattr(meeting.Dialog, 'reply', lambda *_: pytest.fail('Закрытие вызывает диалоговую модель'))
    events = []

    def protocol(transcript, **_):
        texts = [row['text'] for row in transcript['segments']]
        assert texts.index(question) < texts.index(events[0])
        # После «всё подтверждаете» агент остаётся; уходит, когда отпустят (Максим, 27.11).
        assert events[1] == 'Хорошо, до связи.'
        assert events[2] == 'capture stopped'
        assert set(events[3:]) == {'recognizer finished', 'left room'}
        return {'summary': 'Сверили план.', 'agreements': [], 'open_questions': [], 'risks': [], 'followups': [],
                'tasks': [{'text': 'Сверить прогноз', 'owner': 'Ольга Смирнова', 'due': None, 'sources': [1]}]}

    monkeypatch.setattr('assistant.meeting_protocol.draft_protocol', protocol)

    async def scenario():
        stop, turn = meeting.Stop(), meeting.Turn()
        entered, release, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def busy_mail(_, destination, _service):
            if not destination.thread_id:
                return
            assert workspace.mail_lock.locked()
            entered.set()
            await release.wait()

        original_send_draft = bot.send_draft

        async def publish(bot_instance, destination, publisher, draft):
            assert workspace.mail_lock.locked() and not release.is_set()
            assert destination == workspace.destination(Event.PROTOCOL_APPROVAL)
            await original_send_draft(bot_instance, destination, publisher, draft)
            delivered.set()

        async def evaluate(expression):
            if 'capture(false)' in expression:
                events.append('capture stopped')
            return {'error': None, 'sendingAudio': True, 'sendingVideo': True, 'quietMs': 4000}

        async def close_page():
            events.append('left room')

        async def speak(_page, clip):
            assert not stop.event.is_set()
            events.append(clip.decode())
            if len(events) == 1:
                turn.final(Segment(0, 0.2, 0.25, 'Можешь отключаться.'))

        class Recognizer:
            error = None
            recorded_bytes = 4096
            segments = [Segment(0, 0, 0.02, 'Ольга, сверить прогноз.'), Segment(0, 0.03, 0.08, question)]

            async def __aenter__(self):
                self.record(b'\x00' * self.recorded_bytes)
                turn.final(self.segments[0])
                turn.final(self.segments[1])
                return self

            async def __aexit__(self, *_):
                pass

            async def finish(self):
                events.append('recognizer finished')

        page = SimpleNamespace(frames=(), context=SimpleNamespace(expose_binding=AsyncMock()),
                               evaluate=evaluate, get_by_text=lambda _: None, is_closed=lambda: False, close=close_page)
        monkeypatch.setattr(meeting, 'speak', speak)
        monkeypatch.setattr(meeting, 'Voice', lambda _: SimpleNamespace(say=lambda text: text.encode()))
        monkeypatch.setattr(bot, 'publish_mail_flow', busy_mail)
        monkeypatch.setattr(bot, 'send_draft', publish)
        async with bot.build_application(settings, AsyncMock()) as app:
            scheduler = asyncio.create_task(bot._schedule(app, settings, workspace, None))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                await asyncio.wait_for(meeting.record(
                    page, SimpleNamespace(name='Агент Ивана', seconds=10, leader='Ивана', piper_model=None,
                                          output=settings.meeting_output, manual_join=True),
                    stop, room, [], Recognizer(), turn, service,
                ), 5)
                assert stop.event.is_set()
                assert events[0] == ('Да, подтверждаю. Всё задокументировал, протокол и поручения '
                                     'передам Ивану на утверждение.')
                assert events[0].count('.') == 2
                folder, = settings.meeting_output.iterdir()
                with wave.open(str(folder / 'recording.wav')) as recording:
                    assert recording.getnframes() == 2048
                outbox = json.loads((folder / 'telegram-approval.json').read_text())
                assert 'Сверить прогноз' in outbox['protocol']
                await asyncio.wait_for(delivered.wait(), 6)
                message = fake.find('Протокол на утверждение', 4, button='p:approve:')
                assert 'Сверить прогноз' in message['text']
                await bot._publish_meetings(app.bot, service, config.topic_owner, workspace)
                assert len(fake.thread_messages(4)) == 1
                assert not release.is_set()
            finally:
                scheduler.cancel()
                await asyncio.gather(scheduler, return_exceptions=True)

    run_async(scenario())


def test_protocol_stages_while_smtp_waits_for_mail_delivery(config, monkeypatch):
    service = Service(config, 'p01')
    with service.database() as db, db:
        queue_mail(db, 'mail-in-flight', 'mail_reply', ('p04@company.example',),
                   'Сверка', 'Проверим данные.', service.clock())
    started, release = ThreadEvent(), ThreadEvent()

    def send_message(*_args, **_kwargs):
        started.set()
        assert release.wait(8)

    @contextmanager
    def connect(_transport):
        yield SimpleNamespace(send_message=send_message)

    monkeypatch.setattr(MailTransport, 'connect', connect)
    transport = MailTransport('example.org', 465, 'assistant@example.org', '', '', {},
                              frozenset({'company.example'}))

    async def scenario():
        sending = asyncio.create_task(asyncio.to_thread(service.flush_mail, transport))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            draft = await asyncio.wait_for(asyncio.to_thread(
                service.stage_protocol, 'smtp-parallel', 'Сверка\n\n## Решения\n- План согласован.',
                service.clock(), ('p04@company.example',),
            ), 2)
            assert draft.status == 'draft' and not sending.done()
        finally:
            release.set()
            await sending

    run_async(scenario())
