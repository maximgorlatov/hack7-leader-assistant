import json
import sqlite3
from datetime import date
from pathlib import Path
from textwrap import dedent

import pytest

from assistant import meeting_model
from assistant.meeting_dialog import Dialog, MAX_REPLY_WORDS
from assistant.meeting_protocol import Meeting, draft_protocol, finalize
from assistant.meeting_services import Segment
from assistant.meeting_wrapup import compose_wrapup
from assistant.service import Service
from assistant.settings import Settings


DAY = date(2026, 11, 27)
TURN = Segment(1, 0, 5, 'Дмитрий Козлов сверит модели к понедельнику.')
DRAFT = {'summary': 'Согласовали сравнение моделей.', 'agreements': [],
         'tasks': [{'text': 'Сравнить модели', 'owner': 'Дмитрий Козлов', 'due': '2026-11-30', 'sources': [1]}],
         'open_questions': [], 'risks': [], 'followups': []}


@pytest.fixture
def cli(tmp_path, monkeypatch):
    cli = tmp_path / 'claude'
    cli.write_text(dedent(f"""\
        #!/usr/bin/env python3
        import json, sys
        from pathlib import Path
        base = Path(__file__)
        log = base.with_suffix('.log')
        call = {{'flags': sys.argv[1:], 'prompt': sys.stdin.read()}}
        index = len(log.read_text().splitlines()) if log.exists() else 0
        with log.open('a') as out:
            out.write(json.dumps(call) + '\\n')
        result = json.loads(base.with_suffix('.json').read_text())[index]
        print(json.dumps({{'structured_output': result, 'usage': {{'input_tokens': 21, 'output_tokens': 4}}}}))
    """))
    cli.chmod(0o755)
    monkeypatch.setenv('CLAUDE_BIN', str(cli))
    monkeypatch.setenv('CLAUDE_MODEL', 'claude-fixture')
    monkeypatch.delenv('MEETING_MODEL_PROVIDER', raising=False)
    monkeypatch.setattr(meeting_model, 'gemini_json', lambda *_args, **_kwargs: pytest.fail('Unexpected fallback'))

    def prepare(*answers):
        cli.with_suffix('.json').write_text(json.dumps(answers, ensure_ascii=False))

    def calls():
        return [json.loads(line) for line in cli.with_suffix('.log').read_text().splitlines()]

    return prepare, calls


def test_protocol_defaults_to_claude_and_retries_invalid_answer(tmp_path, cli):
    prepare, calls = cli
    prepare({'summary': 'Обрыв ответа'}, DRAFT)
    config = tmp_path / 'config'
    config.write_text('MODEL_PROVIDER=gigachat\nCHAT_PROVIDER=codex\nMODEL_TARIFFS_RUB={"claude":[100,200]}\n')
    service = Service(Settings(env_file=config, state=tmp_path / 'state', profiles=Path('profiles')), 'p01')
    meeting = Meeting('p01', 'Проверка', DAY.isoformat())
    folder = meeting.save_transcript(tmp_path, [TURN], error=None)
    result = finalize(folder, service=service)
    assert 'Сравнить модели ⟨s1⟩; Исполнитель: Дмитрий Козлов; Срок: 2026-11-30' in result.read_text()
    first, second = calls()
    assert json.loads(first['prompt'])['segments'][0]['text'] == TURN.text
    flags = first['flags']
    assert flags[flags.index('--model') + 1] == 'claude-fixture'
    assert set(json.loads(flags[flags.index('--json-schema') + 1])['required']) == set(DRAFT)
    assert any('всеми обязательными полями' in flag for flag in second['flags'])
    with sqlite3.connect(service.directory / 'model-usage.sqlite3') as db:
        rows = db.execute('SELECT operation, provider, model, input_tokens, output_tokens, rub FROM calls').fetchall()
    assert rows == [('protocol', 'claude', 'claude-fixture', 21, 4, '0.0029')] * 2


def test_protocol_rejects_bad_source_after_one_retry(tmp_path, cli):
    prepare, calls = cli
    incomplete = {**DRAFT, 'tasks': [{**DRAFT['tasks'][0], 'sources': [99]}]}
    prepare(incomplete, incomplete)
    folder = Meeting('p01', 'Проверка', DAY.isoformat()).save_transcript(tmp_path, [TURN], error=None)
    with pytest.raises(RuntimeError, match='после повторного запроса.*отсутствующий фрагмент'):
        finalize(folder)
    assert len(calls()) == 2
    assert not (folder / 'telegram-approval.json').exists()


def test_dialog_and_wrapup_use_claude(cli):
    prepare, calls = cli
    prepare({'reply': 'слово ' * 50, 'asked_next': True},
            {'contributions': [{'speaker': 1, 'text': 'Сверит модели', 'sources': [1]}], 'tasks': []})
    dialog = Dialog('Проверка', 'Иван Петров', DAY, agenda=['Кто сравнит?'])
    assert len(dialog.reply('Какой следующий вопрос?').split()) == MAX_REPLY_WORDS
    assert not dialog.agenda
    assert 'Спикер 1, от тебя услышали Сверит модели.' in compose_wrapup('Проверка', DAY, [TURN]).speech
    assert len(calls()) == 2


def test_gemini_is_only_an_explicit_backup(tmp_path, cli, monkeypatch):
    prepare, calls = cli
    prepare({}, DRAFT)
    settings = Settings(env_file=tmp_path / 'missing').env() | {'MEETING_MODEL_PROVIDER': 'gemini'}
    requests = []

    def gemini(method, payload, *, timeout):
        requests.append((method, payload))
        return {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': json.dumps(DRAFT)}]}}]}

    monkeypatch.setattr(meeting_model, 'gemini_json', gemini)
    folder = Meeting('p01', 'Проверка', DAY.isoformat()).save_transcript(tmp_path, [TURN], error=None)
    transcript = json.loads((folder / 'transcript.json').read_text())
    assert draft_protocol(transcript, settings=settings) == DRAFT
    assert len(requests) == 1 and len(calls()) == 1
    assert draft_protocol(transcript, settings=settings) == DRAFT
    assert len(requests) == 1 and len(calls()) == 2
