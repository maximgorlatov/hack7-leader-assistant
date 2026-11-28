import json
import os
import re
import shutil
import subprocess
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.agent import _snapshot_protocols
from assistant.bot import tick_chat
from assistant.chat import answer_question
from assistant.meeting_protocol import Meeting, finalize
from assistant.meeting_services import Segment, wav_sink
from assistant.protocols import parse_protocol
from assistant.recording_stt import deepgram, speechkit, transcribe
from assistant.service import Service
from assistant.settings import Settings
from assistant.topics import Topic, Workspace
from assistant.web import create_app
from test_integrations import run_async, wakeable_loop

QUOTE = 'Сверим северный прогноз до пятницы.'
TITLE = 'Северный прогноз'
WEEK_END = '2027-01-15'
PROTOCOL = {
    'summary': QUOTE,
    'agreements': [], 'open_questions': [], 'risks': [], 'followups': [],
    'tasks': [{'text': 'Сверить прогноз', 'owner': 'Анна Волкова', 'due': WEEK_END, 'sources': [1]}],
}


@pytest.fixture
def stand(tmp_path, monkeypatch, org_dataset):
    monkeypatch.setenv('WEB_TOKEN', 'test-recorder-token')
    monkeypatch.setenv('DEEPGRAM_API_KEY', 'test-deepgram-token')
    settings = Settings(env_file=tmp_path / 'unused', state=tmp_path / 'state',
                        dataset=org_dataset, profiles=Path('profiles').resolve(), demo=True)

    with TestClient(create_app(settings), backend_options={'loop_factory': wakeable_loop}) as client:
        yield client, settings


@pytest.fixture
def recognizer(monkeypatch):
    segments = [Segment(0, 0, .12, QUOTE), Segment(1, .12, .25, 'Зафиксировали.')]
    stub = Mock(return_value=segments)
    monkeypatch.setattr('assistant.recording_stt.deepgram', stub)
    monkeypatch.setattr('assistant.meeting_protocol.draft_protocol', lambda transcript, **_: PROTOCOL)
    return stub


@pytest.fixture
def wav(tmp_path):
    path = tmp_path / 'sample.wav'
    with wave.open(str(path), 'wb') as audio:
        audio.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        audio.writeframes(b'\x20\x01' * 4000)
    return path


def login(client):
    response = client.post('/login', data={'token': 'test-recorder-token'}, follow_redirects=False)
    assert response.status_code == 303
    page = client.get('/record')
    assert page.status_code == 200
    assert 'Начать запись' in page.text
    csrf, = re.findall(r'data-csrf="([^"]+)"', page.text)
    return {'X-CSRF-Token': csrf}


def open_recording(client, headers, extension='wav', recipients=()):
    identifier = uuid4()
    path = f'/record/api/p01/{identifier}'
    start = dict(title=TITLE, extension=extension, provider='deepgram', recipients=recipients)
    assert client.put(path, json=start, headers=headers).json()['status'] == 'uploading'
    return identifier, path, start


def stop_recording(client, path, headers, count):
    ended_at = datetime.now(UTC) - timedelta(seconds=3)
    response = client.post(path + '/finish', headers=headers, json={'count': count, 'ended_at': ended_at.isoformat()})
    assert response.status_code == 202, response.text
    return response


def audio_tools():
    if not shutil.which('ffmpeg'):
        pytest.skip('Требуется ffmpeg')


def test_finalize_recovers_agent_lines_and_keeps_sources_stable(tmp_path):
    meeting = Meeting('p01', TITLE, '2026-11-26')
    folder = meeting.save_transcript(tmp_path, [Segment(0, 0, 2, QUOTE)], error=None)
    (folder / 'dialog.txt').write_text(f'Участник: {QUOTE}\nАгент: Записал.\n', encoding='utf-8')
    draft = {**PROTOCOL, 'tasks': [{**PROTOCOL['tasks'][0], 'due': 'до пятницы', 'sources': [1, 2]}]}
    builder = Mock(return_value=draft)
    path = finalize(folder, draft_builder=builder)
    assert finalize(folder, draft_builder=builder) == path
    builder.assert_called_once()
    segments = json.loads((folder / 'transcript.json').read_text())['segments']
    assert [(item['id'], item['speaker'], item['start']) for item in segments] == [(1, 0, 0), (2, 'Агент', 2)]
    assert builder.call_args.args[0]['segments'] == segments
    task, = parse_protocol(path.read_text(), str(path)).mentions
    assert task.due.isoformat() == '2026-11-27'


def test_wav_header_is_current_at_checkpoints_before_close(tmp_path, monkeypatch):
    now = 0
    monkeypatch.setattr('assistant.meeting_services.time.monotonic', lambda: now)
    path = tmp_path / 'recording.wav'
    with path.open('wb') as out, wave.open(out, 'wb') as wav:
        wav.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        write = wav_sink(wav, out)
        for now in (0, 5, 10):
            write(b'\0\0' * 10)
        with wave.open(str(path), 'rb') as recovered:
            assert recovered.getnframes() == 30
            assert len(recovered.readframes(30)) == 60


def test_parts_replayed_after_lost_ack_and_joined(stand, wav, recognizer):
    audio_tools()
    client, settings = stand
    assert client.get('/record', follow_redirects=False).status_code == 303
    assert client.get('/record/api/p01').status_code == 401
    headers = login(client)
    identifier, path, start = open_recording(client, headers, recipients=['p04@company.example'])
    payload = wav.read_bytes()
    pieces = [payload[:200], payload[200:1000], payload[1000:]]
    assert client.put(path + '/parts/0', content=pieces[0]).status_code == 403
    assert client.put(path + '/parts/1', content=pieces[1], headers=headers).status_code == 409
    client.put(path + '/parts/0', content=pieces[0], headers=headers)  # Ответ теряется на стороне клиента.
    assert client.post(path + '/finish', headers=headers, json={
        'count': 3, 'ended_at': datetime.now(UTC).isoformat(),
    }).status_code == 409
    assert client.put(path, json=start, headers=headers).json()['received'] == 1
    assert client.put(path + '/parts/0', content=pieces[0], headers=headers).json()['received'] == 1
    assert client.put(path + '/parts/0', content=b'other', headers=headers).status_code == 409
    for index, part in enumerate(pieces[1:], 1):
        assert client.put(f'{path}/parts/{index}', content=part, headers=headers).json()['received'] == index + 1

    stop_recording(client, path, headers, len(pieces))
    assert client.get(path).json()['status'] == 'ready'
    assert stop_recording(client, path, headers, len(pieces)).json()['status'] == 'ready'
    recognizer.assert_called_once()
    _, _, key, names = recognizer.call_args.args
    assert key == 'test-deepgram-token'
    assert names == ['Иван Петров', 'Анна Волкова']
    folder = settings.state / 'p01' / 'recordings' / identifier.hex
    with wave.open(str(folder / 'recording.wav')) as joined, wave.open(str(wav)) as original:
        assert joined.readframes(joined.getnframes()) == original.readframes(original.getnframes())
    assert json.loads((folder / 'metrics.json').read_text())['end_to_protocol_seconds'] >= 3
    assert (folder / 'meeting-Summary.txt').is_file()
    assert QUOTE in (folder / 'meeting-transcript.txt').read_text()
    detail = f'/record/p01/meeting/{identifier}'
    assert client.get(detail + '/audio', headers={'Range': 'bytes=0-31'}).status_code == 206
    assert 'Расшифровка' in client.get(detail).text
    assert 'Протокол на утверждение' in client.get(detail).text


@pytest.mark.parametrize('extension', ['mp3', 'm4a', 'mp4', 'wav'])
def test_upload_uses_same_pipeline(stand, wav, recognizer, tmp_path, extension):
    audio_tools()
    client, settings = stand
    headers = login(client)
    identifier, path, _ = open_recording(client, headers, extension)
    audio = wav
    if extension != 'wav':
        audio = tmp_path / f'upload.{extension}'
        subprocess.run(['ffmpeg', '-v', 'error', '-i', str(wav), str(audio)], check=True)
    assert client.put(path + '/parts/0', content=audio.read_bytes(), headers=headers).status_code == 200
    stop_recording(client, path, headers, 1)
    assert client.get(path).json()['status'] == 'ready'
    service = Service(settings, 'p01')
    draft = service.recording_draft(identifier.hex)
    assert draft and 'Встреча записывалась.' in draft.body
    assert client.post(path + '/approve', json={'revision': draft.revision}, headers=headers).is_success
    with service.database() as db:
        assert not db.execute("SELECT 1 FROM artifacts WHERE kind='protocol'").fetchall()


def test_protocol_in_meetings_topic_and_quote_in_assistant(stand, wav, recognizer, tmp_path, monkeypatch):
    audio_tools()
    client, settings = stand
    headers = login(client)
    identifier, path, _ = open_recording(client, headers, recipients=['p04@company.example'])
    client.put(path + '/parts/0', content=wav.read_bytes(), headers=headers)
    stop_recording(client, path, headers, 1)
    service = Service(settings, 'p01')
    draft, = service.drafts(unannounced=True)
    with service.registry() as registry:
        pending, = registry.pending()
        assert pending.mention.due.isoformat() == WEEK_END
        assert pending.mention.owner == 'Анна Волкова'

    sent = []

    async def send_draft(bot, destination, service, draft):
        sent.append((destination, draft, service.profile.id))

    async def noop(*args, **kwargs):
        pass

    monkeypatch.setattr('assistant.bot.send_draft', send_draft)
    for function in ('send_plan', 'send_pending_mail', 'send_task_notices', 'send_hours', 'send_briefing', 'send_protection'):
        monkeypatch.setattr(f'assistant.bot.{function}', noop)
    workspace = Workspace(-100, {topic.value: index for index, topic in enumerate(Topic, 1)})
    run_async(tick_chat(None, settings, 123, 'p01', workspace=workspace))
    destination, published, profile = sent[0]
    assert (destination.chat_id, destination.thread_id, published.id, profile) == (
        -100, workspace.threads[Topic.MEETINGS], draft.id, 'p01',
    )
    assert len(sent) == 1 and service.drafts(unannounced=True) == ()
    question = f'Что говорили на встрече «{TITLE}»?'
    archive = tmp_path / 'snapshot'
    _snapshot_protocols(service, archive, (), question)
    assert QUOTE in (archive / 'recordings.json').read_text()

    def respond(prompt):
        context = json.loads(prompt.partition('<data_json>\n')[2].partition('\n</data_json>')[0])
        first = context['protocols'][0]
        assert first['kind'] == 'transcript' and first['meeting'] == TITLE
        assert f'00:00 · Спикер 1 · {QUOTE}' in first['fragment']
        return json.dumps({'answer': f'На встрече «{TITLE}» (00:00) сказали: «{QUOTE}»', 'action': None})

    assert QUOTE in answer_question(service, question, (Mock(respond=respond),)).text
    empty_archive = tmp_path / 'empty-archive'
    empty_archive.mkdir()
    with service.chat_memory() as memory:
        memory.index(service.profile, tmp_path, empty_archive)
        assert QUOTE in memory.search(service.profile, question, recordings_only=True)[0].source.fragment
    updated, _ = service.edit_protocol(draft.id, draft.revision, 'Сверить прогноз => Проверить прогноз')
    assert client.post(path + '/approve', json={'revision': updated.revision}, headers=headers).is_success
    approved = settings.state / 'p01' / 'recordings' / identifier.hex / 'approved-Summary.txt'
    assert 'Проверить прогноз' in approved.read_text()
    with service.registry() as registry:
        assignment, = registry.assignments()
        assert 'Проверить прогноз' in assignment.title
        assert assignment.deadline[0].isoformat() == WEEK_END
    assert client.delete(path, headers=headers).status_code == 204
    assert client.get(path).status_code == 404
    with service.chat_memory() as memory:
        assert not memory.search('p01', question, recordings_only=True)


def test_silent_audio_remains_playable_without_draft(stand, wav, recognizer):
    audio_tools()
    client, settings = stand
    recognizer.return_value = []
    headers = login(client)
    identifier, path, _ = open_recording(client, headers)
    client.put(path + '/parts/0', content=wav.read_bytes(), headers=headers)
    stop_recording(client, path, headers, 1)
    item = client.get(path).json()
    assert item['status'] == 'error' and 'Речь не обнаружена' in item['error']
    assert client.get(f'/record/p01/meeting/{identifier}/audio').status_code == 200
    assert Service(settings, 'p01').drafts() == ()


def test_recognition_http_contracts(wav):
    def replay(request):
        if request.url.host == 'api.deepgram.com':
            assert request.headers['Authorization'] == 'Token test'
            assert request.read() == wav.read_bytes()
            assert request.url.params['model'] == 'nova-3'
            assert request.url.params['language'] == 'ru'
            assert request.url.params['diarize_model'] == 'latest'
            assert request.url.params.get_list('keyterm') == ['Иван Петров', 'Анна Волкова']
            return httpx.Response(200, json={'results': {'utterances': [
                {'speaker': 1, 'start': 0, 'end': 1, 'transcript': QUOTE},
            ]}})
        assert request.headers['Authorization'] == 'Api-Key test'
        if request.url.path.endswith('recognizeFileAsync'):
            assert json.loads(request.read())['speakerLabeling']['speakerLabeling'] == 'SPEAKER_LABELING_ENABLED'
            return httpx.Response(200, json={'id': 'test-operation'})
        if request.url.path.endswith('test-operation'):
            return httpx.Response(200, json={'done': True})
        assert request.url.params['operationId'] == 'test-operation'
        final = dict(alternatives=[dict(text=QUOTE, startTimeMs='0', endTimeMs='1000')], channelTag='1')
        return httpx.Response(200, text=json.dumps({'result': {'final': final, 'audioCursors': {'finalIndex': '0'}}}))

    with httpx.Client(transport=httpx.MockTransport(replay)) as client:
        assert deepgram(client, wav, 'test', ['Иван Петров', 'Анна Волкова']) == [Segment(1, 0, 1, QUOTE)]
        assert speechkit(client, wav, 'test') == [Segment(1, 0, 1, QUOTE)]


def test_recognition_batch_offsets_and_speaker_ids(wav, monkeypatch):
    def recognize(client, part, key, keyterms):
        with wave.open(str(part), 'rb') as audio:
            duration = audio.getnframes() / audio.getframerate()
        return [Segment(8, 0, duration, QUOTE)]

    monkeypatch.setattr('assistant.recording_stt.BATCH_FRAMES', 1600)
    monkeypatch.setattr('assistant.recording_stt.deepgram', recognize)
    assert transcribe(wav, 'deepgram', 'test', []) == [
        Segment(0, 0, 0.1, QUOTE), Segment(1, 0.1, 0.2, QUOTE), Segment(2, 0.2, 0.25, QUOTE),
    ]


def test_browser_queue_retries_after_network_loss():
    if not shutil.which('node'):
        pytest.skip('Требуется Node.js')
    subprocess.run(['node', '--test', 'tests/recording_queue.test.cjs'], check=True)


@pytest.mark.skipif(not os.environ.get('RECORDER_CHROMIUM'), reason='Укажите RECORDER_CHROMIUM для браузерного теста')
def test_browser_recording_keeps_chunks_until_network_returns(stand, recognizer):
    audio_tools()
    playwright = pytest.importorskip('playwright.sync_api')
    client, _ = stand
    login(client)
    offline = False
    sent_indexes = []

    def proxy(route):
        url = urlsplit(route.request.url)
        if offline and url.path.startswith('/record/api/'):
            return route.abort('internetdisconnected')
        part = re.search(r'/parts/(\d+)$', url.path)
        if part:
            sent_indexes.append(int(part[1]))
        response = client.request(
            route.request.method, url.path + ('?' + url.query if url.query else ''),
            content=route.request.post_data_buffer,
            headers=route.request.headers,
        )
        route.fulfill(status=response.status_code, body=response.content,
                      headers={'content-type': response.headers.get('content-type', 'text/html')})

    with playwright.sync_playwright() as engine:
        executable = os.environ.get('RECORDER_CHROMIUM') or engine.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip('Требуется установленный Chromium (RECORDER_CHROMIUM)')
        browser = engine.chromium.launch(executable_path=executable, args=['--use-fake-device-for-media-stream'])
        page = browser.new_page(permissions=['microphone'])
        page.route('**/*', proxy)
        page.add_init_script("""
          const start = MediaRecorder.prototype.start;
          MediaRecorder.prototype.start = function(ms) {
            if (ms !== 10000) throw new Error('Неверный интервал записи');
            return start.call(this, 250);
          };
          navigator.mediaDevices.getDisplayMedia = async () => {
            const canvas = document.createElement('canvas');
            const display = canvas.captureStream();
            const mic = await navigator.mediaDevices.getUserMedia({audio: true});
            display.addTrack(mic.getAudioTracks()[0]);
            window.displayVideo = display.getVideoTracks()[0];
            return display;
          };
        """)
        page.goto('http://localhost/record')
        page.locator('#meeting-title').fill(TITLE)
        page.locator('#confirm-record').uncheck()
        page.locator('#record-toggle').click()
        playwright.expect(page.locator('#capture-status')).to_have_text('Идёт запись.')
        page.wait_for_function("document.querySelector('#recent small')?.textContent.includes('Загрузка')")
        assert sent_indexes and sent_indexes[0] == 0
        offline = True
        page.locator('#upload-status').wait_for(state='visible')
        page.evaluate("window.displayVideo.dispatchEvent(new Event('ended'))")
        playwright.expect(page.locator('#record-toggle')).to_have_text('Начать запись')
        playwright.expect(page.locator('#capture-status')).to_have_text('Захват вкладки завершён.')
        page.locator('#record-toggle').wait_for(state='visible')
        playwright.expect(page.locator('#record-toggle')).to_be_enabled()
        offline = False
        page.reload()  # Восстановление очереди из IndexedDB в новом документе.
        playwright.expect(page.locator('#recent small')).to_contain_text('Протокол готов', timeout=10000)
        assert sent_indexes == list(range(len(sent_indexes))) and len(sent_indexes) >= 2
        page.get_by_role('link', name=TITLE).click()
        playwright.expect(page.get_by_role('heading', name='Протокол на утверждение')).to_be_visible()
        browser.close()
