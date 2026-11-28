import asyncio
import json
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from assistant.meeting_services import Segment
from assistant.meeting_wrapup import SilenceTrigger, Wrapup, announce_wrapup, compose_wrapup, extract_notes
from assistant.providers import ProviderError
from assistant.service import Service
from assistant.settings import Settings

NOW = datetime(2026, 7, 14, 13, tzinfo=ZoneInfo('Europe/Moscow'))


def test_silence_uses_latest_speech_and_command_bypasses_waiting():
    clock = Mock(return_value=0.0)
    trigger = SilenceTrigger(5, clock=clock)
    assert not trigger.ready()
    trigger.speech()
    clock.return_value = 4.0
    assert not trigger.ready() and trigger.ready(command=True)
    trigger.speech()
    clock.return_value = 8.0
    assert not trigger.ready()
    clock.return_value = 9.0
    assert trigger.ready()
    trigger.finished = True
    assert not trigger.ready(command=True)


def test_extractor_sends_structured_schema_and_checks_completion(monkeypatch):
    transcript = {'segments': [{'id': 1, 'speaker': 0, 'text': 'Сверю данные'}]}
    notes = {'contributions': [], 'tasks': []}
    answer = {'finishReason': 'STOP', 'content': {'parts': [{'text': json.dumps(notes)}]}}
    provider = Mock(return_value={'candidates': [answer]})
    monkeypatch.setattr('assistant.meeting_model.claude_provider',
                        lambda *args, **kwargs: Mock(respond_json=Mock(side_effect=ProviderError('Claude недоступен'))))
    monkeypatch.setattr('assistant.meeting_model.gemini_json', provider)
    settings = {'MEETING_MODEL_PROVIDER': 'gemini'}
    assert extract_notes(transcript, settings=settings) == notes
    payload = provider.call_args.args[1]
    assert json.loads(payload['contents'][0]['parts'][0]['text']) == transcript
    assert payload['generationConfig']['responseJsonSchema']['required'] == ['contributions', 'tasks']
    answer['finishReason'] = 'MAX_TOKENS'
    with pytest.raises(RuntimeError, match='полный структурированный итог'):
        extract_notes(transcript, settings=settings)


def test_announces_once_and_stages_before_playback(monkeypatch):
    clock = Mock(return_value=0.0)
    trigger = SilenceTrigger(5, clock=clock)
    trigger.speech()
    calls = []

    async def in_process(call, *args, **kwargs):
        return call(*args, **kwargs)

    def synthesize(self, path):
        calls.append('synthesize')
        return b'wav'

    async def play(wave):
        assert wave == b'wav'
        if 'failed_play' not in calls:
            calls.append('failed_play')
            raise OSError('speaker disconnected')
        calls.append('play')

    monkeypatch.setattr('assistant.meeting_wrapup.asyncio.to_thread', in_process)
    monkeypatch.setattr(Wrapup, 'synthesize', synthesize)
    segments = [Segment(0, 0, 1, 'Сверю данные')]

    async def announce(*, command=False):
        return await announce_wrapup(
            trigger, 'Сверка', NOW.date(), segments, command=command,
            stage=lambda _: calls.append('stage'), play=play,
            extract=lambda _: {'contributions': [], 'tasks': []},
        )

    async def scenario():
        assert await announce() is None
        with pytest.raises(OSError, match='speaker disconnected'):
            await announce(command=True)
        assert await announce(command=True) is not None
        assert await announce(command=True) is None

    asyncio.run(scenario())
    assert calls == ['stage', 'synthesize', 'failed_play', 'synthesize', 'play']


def test_real_protocol_speaker_attribution_and_normal_approval(customer_dataset, tmp_path, monkeypatch):
    source, = customer_dataset.parent.joinpath('protocols').rglob('07-14*Summary.txt')
    lines = source.read_text(encoding='utf-8').splitlines()
    # The archive transcript has timestamps but no speaker IDs. Use only the
    # protocol lines that explicitly index the speaker for this fixture.
    speaker_2 = next(line for line in lines if 'Speaker 2 пришлет в группу' in line)
    speaker_4 = next(line for line in lines if 'Speaker 4 составит и пришлет' in line)
    segments = [Segment(2, 0, 6, speaker_2), Segment(4, 6, 12, speaker_4)]

    def extract(transcript):
        assert [turn['speaker'] for turn in transcript['segments']] == [2, 4]
        assert transcript['segments'][0]['text'] == speaker_2
        return {
            'contributions': [
                dict(speaker=2, text='варианты формулировок для договора', sources=[1]),
                dict(speaker=4, text='план презентационных материалов', sources=[2]),
            ],
            'tasks': [
                dict(speaker=2, owner=None, task='Прислать список формулировок услуг', due=None, sources=[1]),
                dict(speaker=4, owner=None, task='Прислать дорожную карту презентации', due=None, sources=[2]),
            ],
        }

    wrapup = compose_wrapup(lines[0], NOW.date(), segments, extract=extract)
    assert wrapup.speech.startswith('Коллеги, я всё понял.')
    assert 'Спикер 2, от тебя услышали варианты формулировок' in wrapup.speech
    assert 'Спикер 4, от тебя услышали план' in wrapup.speech
    assert wrapup.speech.endswith('На этом заканчиваю, обсуждайте дальше.')
    assert wrapup.speech.count('Срок нужно уточнить') == 2

    fake_voice = Mock()
    fake_voice.return_value.say.return_value = b'wave-audio'
    monkeypatch.setattr('assistant.meeting_wrapup.Voice', fake_voice)
    voice_path = Path('ru_RU-irina-medium.onnx')
    assert wrapup.synthesize() == b'wave-audio'
    fake_voice.assert_called_once_with(voice_path)
    fake_voice.return_value.say.assert_called_once_with(wrapup.speech)

    service = Service(Settings(state=tmp_path, profiles=Path('profiles'), dataset=customer_dataset), 'p01', clock=lambda: NOW)
    draft = service.stage_meeting_wrapup('07-14', wrapup, NOW, ('p04@company.example',))
    assert service.stage_meeting_wrapup('07-14', wrapup, NOW, ('p04@company.example',)) == draft
    with service.registry() as registry:
        assert [item.mention.owner for item in registry.pending()] == ['Спикер 2', 'Спикер 4']
        assert not registry.assignments()
        assert not registry.outbox()

    service.approve_protocol(draft.id, draft.revision)
    with service.registry() as registry:
        assert registry.pending() == ()
        assert len(registry.assignments()) == 2
        assert {notice.kind for notice in registry.outbox()} == {'assign_owner'}


def test_named_assignments_keep_sourced_deadline_and_start_followup_after_approval(tmp_path, org_dataset):
    segments = [Segment(0, 0, 8, 'Я сверю данные до 16:00.'), Segment(1, 8, 12, 'Сверяем.')]
    notes = {
        'contributions': [dict(speaker=0, text='сверку данных', sources=[1])],
        'tasks': [dict(speaker=0, owner=None, task='Сверить данные', due='до 16:00', sources=[1])],
    }
    wrapup = compose_wrapup('Сверка', NOW.date(), segments, speaker_names={0: 'Анна Волкова'},
                            extract=lambda _: notes)
    assert 'Тебе поручаем Сверить данные до 16:00.' in wrapup.speech
    service = Service(Settings(state=tmp_path, profiles=Path('profiles'), dataset=org_dataset), 'p01', clock=lambda: NOW)
    draft = service.stage_meeting_wrapup('сверка', wrapup, NOW, ('p04@company.example',))
    service.approve_protocol(draft.id, draft.revision)
    with service.database() as db:
        assert db.execute('SELECT assignee, due FROM followup_tasks').fetchone()[:] == (
            'p04', '2026-07-14T15:00:00.000000+00:00',
        )
    notes['contributions'][0]['sources'] = [2]
    with pytest.raises(ValueError, match='не принадлежит'):
        compose_wrapup('Сверка', NOW.date(), segments, extract=lambda _: notes)
