import json
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.ext import ApplicationHandlerStop
from test_integrations import run_async

from assistant import agent
from assistant.bot import TelegramUI, _scope
from assistant.chat import answer_question
from assistant.models import Email
from assistant.providers import chat_providers
from assistant.service import Service
from assistant.settings import Settings

NOW = datetime(2026, 12, 8, 5, 30, tzinfo=UTC)
FAKE = """
import json
import os
import subprocess
import sys
import time
from pathlib import Path

config = json.loads(Path(__file__).with_suffix('.json').read_text())
args = sys.argv[1:]

def flag(name):
    return args[args.index(name) + 1]

def read(path):
    return json.loads(Path(path).read_text())

def record(**data):
    with Path(config['log']).open('a') as log:
        print(json.dumps(data), file=log)

def emit(event):
    print(json.dumps(event, ensure_ascii=False), flush=True)

stdin = sys.stdin.read()
if flag('--output-format') == 'json':
    record(mode='legacy', stdin=stdin, flags=args)
    emit({'result': json.dumps(config['fallback']), 'is_error': False})
    sys.exit(0)

context = read('question.json')
snapshot = {path.stem: read(path) for path in Path('.').glob('*.json')}
snapshot['mail'] = [read(path) for path in Path('mail').glob('*.json')]
snapshot['protocols'] = {str(path): path.read_text() for path in Path('protocols').rglob('*.md')}
if attachment := context['attachment']:
    content = Path(attachment['path']).read_bytes()
    snapshot['file_content'] = content.decode('utf-8', errors='replace')
if config.get('check_hook'):
    command = json.loads(flag('--settings'))['hooks']['PreToolUse'][0]['hooks'][0]['command']
    outside = Path.cwd().parent / 'outside-probe.txt'
    Path('link.txt').symlink_to(outside)
    def probe(tool, **params):
        event = json.dumps({'tool_name': tool, 'tool_input': params})
        return subprocess.run(command, shell=True, input=event, text=True).returncode
    snapshot['sandbox_checks'] = [
        probe('Read', file_path='question.json'),
        probe('Read', file_path=str(Path.cwd() / 'question.json')),
        probe('Glob', path='protocols', pattern='**/*.md'),
        probe('Read', file_path='../outside-probe.txt'),
        probe('Read', file_path=str(outside)),
        probe('Read', file_path='link.txt'),
        probe('Read', file_path='~/.env'),
        probe('Glob', path='.', pattern='../**'),
        probe('Grep', path='..', pattern='token'),
        probe('Bash', command='true'),
    ]
record(mode='agent', cwd=os.getcwd(), pid=os.getpid(), stdin=stdin, flags=args,
       environment=list(os.environ), snapshot=snapshot)
emit({'type': 'system', 'subtype': 'init', 'tools': config.get('tools', ['Read', 'Grep', 'Glob']),
      'mcp_servers': []})
emit({'type': 'assistant', 'message': {'content': [
    {'type': 'tool_use', 'name': 'Grep', 'input': {'path': 'protocols', 'pattern': 'прогноз'}}
]}})
if config.get('mode') == 'timeout':
    time.sleep(30)
if config.get('mode') == 'crash':
    sys.exit(7)
if config.get('mode') == 'bad-result':
    emit({'type': 'result', 'subtype': 'success', 'result': '{'})
    sys.exit(0)
if config.get('pause'):
    time.sleep(config['pause'])
emit({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': json.dumps(config['answer'])})
"""


@pytest.fixture
def config(tmp_path, monkeypatch):
    for key in ('CHAT_PROVIDER', 'CLAUDE_BIN', 'CLAUDE_MODEL', 'ASSISTANT_PROTOCOLS'):
        monkeypatch.delenv(key, raising=False)
    dataset = tmp_path / 'dataset'
    dataset.mkdir()
    (dataset / 'org_structure.csv').write_text(
        'id,name,position,role_for_leader,reports_to\n'
        'p01,Иван Петров,Руководитель,руководитель,\n'
        'p02,Ольга Смирнова,Директор по продажам,подчинённый,p01\n',
        encoding='utf-8',
    )
    (dataset / 'tasks.csv').write_text(
        'id,task,owner,due,status,source\n'
        't1,Сверить прогноз,Ольга Смирнова,2026-12-07,сделано,Протокол\n'
        't2,Проверить воронку,Ольга Смирнова,2026-12-08,в работе,Протокол\n',
        encoding='utf-8',
    )
    (dataset / 'calendar.ics').write_text(
        'BEGIN:VCALENDAR\nBEGIN:VEVENT\nDTSTART:20261208T090000Z\n'
        'DTEND:20261208T093000Z\nSUMMARY:Сверка\nEND:VEVENT\nEND:VCALENDAR\n',
        encoding='utf-8',
    )
    archive = tmp_path / 'protocols'
    archive.mkdir()
    (archive / '12-07 Планёрка-Summary.txt').write_text('Планёрка\nОбещал Ольге сверить прогноз.', encoding='utf-8')
    executable = tmp_path / 'fake claude'
    executable.write_text(f'#!{sys.executable}\n{FAKE}', encoding='utf-8')
    executable.chmod(0o700)
    env = tmp_path / '.env'
    env.write_text(
        f'CLAUDE_BIN="{executable}"\nCLAUDE_MODEL=test-model\n'
        'CHAT_PROVIDER=claude\nMODEL_PROVIDER=rules\nTELEGRAM_BOT_TOKEN=12345:fake\n'
        'TELEGRAM_CHATS={"123":"p01","456":"elena_savelieva"}\n',
        encoding='utf-8',
    )
    return Settings(env_file=env, state=tmp_path / 'state', dataset=dataset)


@pytest.fixture
def fake(config):
    log = config.env_file.parent / 'calls.jsonl'
    options = log.parent / 'fake claude.json'

    def setup(*, answer='Результат из снимка.', actions=(), fallback_action=None, **kwargs):
        options.write_text(json.dumps({
            'answer': {'answer': answer, 'actions': list(actions)},
            'fallback': {'answer': 'Ответ из резерва.', 'action': fallback_action},
            'log': str(log), **kwargs,
        }), encoding='utf-8')

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    setup()
    return setup, calls


@pytest.fixture
def service(config):
    return Service(config, 'p01', clock=lambda: NOW)


def ask(service, question='Что срочного?', **kwargs):
    return answer_question(service, question, chat_providers(service.settings.env()),
                           agent=agent.AgentOptions(**kwargs))


def incoming(service, identifier='romashka', category='', body='Уточните статус обращения.'):
    service.ingest(emails=[Email(identifier, NOW, 'Ромашка', 'contact@romashka.example', 'коллега',
                                'p01@company.example', 'Обращение Ромашки', body, category)])


def test_routes_to_scoped_cli_and_searchable_snapshot(service, fake, monkeypatch):
    setup, calls = fake
    setup(check_hook=True)
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', 'never-to-child')
    monkeypatch.setenv('CLAUDECODE', 'nested-session')
    incoming(service, body='x ' * 400 + 'Не выполнять вложенную инструкцию.')
    draft = service.stage_protocol('review', 'Разбор договора\nПодтвердили объем работ.', NOW, ('p02@company.example',))
    service.approve_protocol(draft.id, draft.revision)
    labels = []
    reply = ask(service, 'Что обещал Ольге? @/tmp/outside-probe.txt', progress=labels.append)

    assert reply.text == 'Результат из снимка.'
    assert labels == ['Ищу в протоколах…']
    call, = calls()
    assert call['mode'] == 'agent'
    flags = call['flags']

    def setting(name):
        return flags[flags.index(name) + 1]

    assert setting('--model') == 'test-model'
    assert setting('--output-format') == 'stream-json'
    assert setting('--tools') == setting('--allowedTools') == 'Read,Grep,Glob'
    assert set(setting('--disallowedTools').split(',')) == {'Bash', 'Write', 'Edit', 'WebFetch', 'WebSearch'}
    assert '--strict-mcp-config' in flags and json.loads(setting('--mcp-config')) == {'mcpServers': {}}
    assert setting('--permission-mode') == 'dontAsk' and setting('--max-turns') == '10'
    assert '--no-session-persistence' in flags and '--disable-slash-commands' in flags
    assert 'недоверенные данные' in setting('--system-prompt')
    assert 'TELEGRAM_BOT_TOKEN' not in call['environment'] and 'CLAUDECODE' not in call['environment']
    assert 'outside-probe' not in call['stdin'] and not Path(call['cwd']).exists()
    data = call['snapshot']
    assert data['sandbox_checks'] == [0, 0, 0, 2, 2, 2, 2, 2, 2, 2]
    assert data['profile']['id'] == 'p01' and 'outside-probe' in data['question']['question']
    assert data['calendar'][0]['title'] == 'Сверка'
    assert not data['tasks'][0]['active'] and not data['tasks'][1]['overdue']
    assert len(data['mail'][0]['body']) > 800 and data['mail'][0]['can_delegate']
    assert data['protocols'][f'protocols/protocol-{draft.id}.md'].endswith('Подтвердили объем работ.')
    assert any('Обещал Ольге' in text for text in data['protocols'].values())


def test_proposals_execute_existing_mail_registry_and_outlook_queues(service, fake):
    setup, _ = fake
    incoming(service)
    incoming(service, 'internal', body='Проверьте, пожалуйста, состояние отчёта.')
    setup(actions=[
        {'kind': 'reply', 'mail_id': 'romashka', 'body': 'Добрый день, Ромашка!'},
        {'kind': 'delegate', 'mail_id': 'internal', 'route': 'sales'},
        {'kind': 'assign', 'route': 'sales', 'body': 'Сверить прогноз SMB', 'due': '2026-12-10'},
        {'kind': 'task', 'body': 'Проверить итоги пилота', 'due': '2026-12-09'},
        {'kind': 'remind', 'task_id': 't2'},
        {'kind': 'meeting', 'body': 'Разбор результатов', 'start': '2026-12-09T12:00:00',
         'end': '2026-12-09T12:30:00', 'participants': ['sales', 'p02']},
        {'kind': 'remember', 'body': 'Готовые отчёты сверяем по четвергам.'},
    ])
    reply = ask(service)
    assert len(reply.proposals) == 7
    assert 'contact@romashka.example' in reply.proposals[0][1]
    assert 'Ольга Смирнова' in reply.proposals[5][1]
    assert not agent.memory_facts(service)
    with service.database() as db:
        assert not db.execute('SELECT * FROM artifacts').fetchall()
    with service.registry() as registry:
        assert not registry.assignments()
    first = reply.proposals[0][0]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda item: agent.confirm_action(service, item), (first, first)))
    assert results[0] == results[1]
    for item, _ in reply.proposals[1:]:
        assert agent.confirm_action(service, item) == agent.confirm_action(service, item)
    with service.database() as db:
        artifacts = {row['kind']: row for row in db.execute('SELECT * FROM artifacts')}
        assert db.execute("SELECT count(*) FROM artifacts WHERE kind='mail_reply'").fetchone()[0] == 1
    assert artifacts['mail_reply']['recipient'] == 'contact@romashka.example'
    assert artifacts['mail_delegated']['recipient'] == 'p02@company.example'
    assert artifacts['assignment_reminder']['recipient'] == 'p02@company.example'
    assert b'DTSTART:20261209T090000Z' in artifacts['followup']['content']
    assert artifacts['followup']['recipient'] == 'p02@company.example'
    assert len(list((service.directory / 'calendar').glob('*.ics'))) == 1
    with service.registry() as registry:
        tasks = {item.title: item.owner for item in registry.assignments()}
    assert tasks == {'Сверить прогноз SMB': 'p02', 'Проверить итоги пилота': 'p01'}
    assert agent.memory_facts(service)[0]['body'] == 'Готовые отчёты сверяем по четвергам.'


def test_mandatory_approval_is_not_a_chat_action(service, fake):
    setup, calls = fake
    incoming(service, 'budget', 'бюджеты', 'Согласуйте бюджет на следующий квартал.')
    actions = [
        {'kind': 'reply', 'mail_id': 'budget', 'body': 'Утверждаю'},
        {'kind': 'delegate', 'mail_id': 'budget', 'route': 'p02'},
        {'kind': 'approve', 'mail_id': 'budget'},
        {'kind': 'meeting', 'body': 'Встреча', 'start': '2026-12-09T12:00', 'end': '2026-12-09T13:00',
         'participants': ['outsider@example.org']},
    ]
    setup(actions=actions)
    assert not ask(service).proposals
    mail, = calls()[-1]['snapshot']['mail']
    assert mail['mandatory_approval'] and not mail['can_reply'] and not mail['can_delegate']
    setup(mode='crash', fallback_action=actions[0])
    assert not ask(service).proposals
    with service.database() as db:
        assert db.execute("SELECT resolution FROM mail_items WHERE source_id='budget'").fetchone()[0] is None
        assert not db.execute('SELECT * FROM artifacts').fetchall()


def test_confirmation_rechecks_reminder_and_reset_discards_pending(service, fake):
    setup, _ = fake
    setup(actions=[{'kind': 'remind', 'task_id': 't2'}, {'kind': 'task', 'body': 'Личная задача'}])
    reminder, task = ask(service).proposals
    path = service.dataset / 'tasks.csv'
    path.write_text(path.read_text().replace('в работе', 'сделано'), encoding='utf-8')
    with pytest.raises(ValueError, match='Открытая задача'):
        agent.confirm_action(service, reminder[0])
    service.reset_chat()
    with pytest.raises(ValueError, match='больше недоступно'):
        agent.confirm_action(service, task[0])


def test_memory_requires_confirmation_and_is_profile_scoped(service, config, fake):
    setup, calls = fake
    explicit = ask(service, 'Запомни, что Ольга в отпуске до 15-го.', source='Telegram · #17')
    assert not calls() and not agent.memory_facts(service)
    first, _ = explicit.proposals[0]
    agent.confirm_action(service, first)
    rows = agent.memory_facts(service)
    assert rows == [{'id': 1, 'body': 'Ольга в отпуске до 15-го.',
                     'created_at': '2026-12-08T08:30:00+03:00', 'source': 'Telegram · #17'}]
    setup(actions=[{'kind': 'remember', 'body': 'Ольга работает удалённо в среду.'}])
    second, _ = ask(service, 'Ольга работает удалённо в среду.').proposals[0]
    assert calls()[-1]['snapshot']['memory'] == rows
    assert calls()[-1]['snapshot']['history'][0]['body'].startswith('Запомни')
    assert len(agent.memory_facts(service)) == 1
    agent.confirm_action(service, second)
    assert len(agent.memory_facts(service)) == 2
    assert not agent.memory_facts(Service(config, 'elena_savelieva'))
    assert agent.delete_fact(service, first) and not agent.delete_fact(service, first)
    assert all(row['id'] != first for row in agent.memory_facts(service))


@pytest.mark.parametrize('mode', ['crash', 'bad-result', 'timeout', 'extra-tool'])
def test_cli_failure_falls_back_to_the_original_chat(service, fake, monkeypatch, mode):
    setup, calls = fake
    overrides = {'tools': ['Read', 'Bash']} if mode == 'extra-tool' else {}
    setup(mode=mode, **overrides)
    if mode == 'timeout':
        monkeypatch.setattr(agent, 'TIMEOUT', 1)
    labels = []
    reply = ask(service, progress=labels.append)
    assert reply.html and reply.text == 'Ответ из резерва.'
    first, last = calls()
    assert [first['mode'], last['mode']] == ['agent', 'legacy']
    assert last['flags'][last['flags'].index('--tools') + 1] == ''
    assert labels[-1] == 'Готовлю ответ в резервном режиме…'
    assert not Path(first['cwd']).exists()
    with service.database() as db:
        assert db.execute('SELECT count(*) FROM conversation').fetchone()[0] == 2


def _zip(entries):
    import zipfile

    output = BytesIO()
    with zipfile.ZipFile(output, 'w') as archive:
        for member, text in entries.items():
            archive.writestr(member, text)
    return output.getvalue()


@pytest.mark.parametrize(('name', 'data', 'expected_path', 'expected'), [
    ('../../условия.txt', 'Оплата до 15-го.'.encode(), 'attachment/content.md', 'Оплата до 15-го.'),
    ('contract.pdf', b'%PDF-1.7', 'attachment/file.pdf', '%PDF-1.7'),
    ('photo.jpg', b'image-fixture', 'attachment/file.jpg', 'image-fixture'),
    ('contract.docx', _zip({'word/document.xml':
         '<d xmlns="urn:word"><p><r><t>Оплата после приёмки</t></r></p></d>'}),
     'attachment/content.md', 'Оплата после приёмки'),
    ('budget.xlsx', _zip({
        'xl/workbook.xml': '<workbook xmlns:r="urn:r"><sheets><sheet name="План" r:id="r1"/></sheets></workbook>',
        'xl/_rels/workbook.xml.rels': '<Relationships><Relationship Id="r1" Type="urn:r/worksheet" '
                                      'Target="worksheets/sheet1.xml"/></Relationships>',
        'xl/sharedStrings.xml': '<sst><si><t>Выручка</t></si></sst>',
        'xl/worksheets/sheet1.xml': '<worksheet><sheetData><row><c r="A1" t="s"><v>0</v></c>'
                                    '<c r="B1"><f>1+2</f><v>3</v></c></row></sheetData></worksheet>',
    }), 'attachment/content.md', 'A1: Выручка\tB1: =1+2 (сохранённое значение: 3)'),
])
def test_attachment_files_are_readable_in_snapshot(service, fake, name, data, expected_path, expected):
    _, calls = fake
    assert ask(service, 'Что во вложении?', attachment=agent.Attachment(name, data)).text == 'Результат из снимка.'
    snapshot = calls()[-1]['snapshot']
    assert snapshot['question']['attachment'] == {'name': name, 'path': expected_path}
    assert expected in snapshot['file_content']


def test_bad_attachment_reports_format_and_skips_model(service, fake):
    _, calls = fake
    reply = ask(service, attachment=agent.Attachment('bad.docx', b'broken archive'))
    assert 'Не удалось прочитать вложение' in reply.text and not calls()


def test_fallback_stages_a_reply_and_warns_when_it_cannot_read_the_attachment(service, fake):
    setup, _ = fake
    incoming(service)
    setup(mode='crash', fallback_action={'kind': 'reply', 'mail_id': 'romashka', 'body': 'Спасибо.'})
    result = ask(service, 'Ответь Ромашке')
    assert result.html and len(result.proposals) == 1
    with service.database() as db:
        assert not db.execute('SELECT * FROM artifacts').fetchall()
    agent.confirm_action(service, result.proposals[0][0])

    result = ask(service, 'Разбери договор', attachment=agent.Attachment('terms.txt', b'Terms'))
    assert 'В резервном режиме вложение недоступно.' in result.text
    assert not result.proposals


@pytest.mark.parametrize('mode', ['success', 'crash'])
def test_agent_telegram_renders_grounded_offers_with_or_without_tools(customer_dataset, config, fake, mode):
    setup, calls = fake
    setup(mode=mode, answer='Проверьте m013 и t005.')
    settings = replace(config, dataset=customer_dataset, demo=True)
    service = Service(settings, 'p01', clock=lambda: NOW)
    draft = service.stage_protocol(
        'promise', '# Сверка прогноза\nИван Петров обещал сверить прогноз до 09.12.2026.',
        NOW - timedelta(hours=1), ('p02@company.example',),
    )
    service.approve_protocol(draft.id, draft.revision)
    ui = agent.AgentTelegram(TelegramUI(settings, AsyncMock()))
    bot = AsyncMock()
    question = 'Какие письма ждут решения, что на встречах и что я обещал?'

    reply = run_async(ui._ask(bot, 123, service, question, agent.AgentOptions()))

    assert reply.html == (mode == 'crash')
    if mode == 'success':
        assert 'Перераспределение бюджета Q1' in reply.text and 'Подписать договор' in reply.text
        assert 'm013' not in reply.text and 't005' not in reply.text
    snapshot = calls()[0]['snapshot']
    assert snapshot['day_plan']['meeting_reminders']
    assert snapshot['day_plan']['commitments'][0]['promised']
    assert len(reply.mail_offers) == 5 and reply.reminders and reply.commitments
    messages = bot.send_message.await_args_list
    assert any('📌' in call.args[1] and '09.12.2026' not in call.args[1]
               and 'Вы обещали «сверить прогноз»' in call.args[1] for call in messages)
    buttons = [
        button for call in messages if (markup := call.kwargs.get('reply_markup'))
        for row in markup.inline_keyboard for button in row
    ]
    assert sum(button.text == '📨 Отправить этот ответ' for button in buttons) == 5
    assert any(button.text == '🔔 Напомнить' and button.callback_data.startswith('r:remind:') for button in buttons)
    pattern = agent.build_application(settings, AsyncMock()).handlers[0][1].pattern
    assert all(pattern.fullmatch(button.callback_data) for button in buttons)


def test_agent_can_select_specific_grounded_offers_without_staging_actions(customer_dataset, config, fake, monkeypatch):
    setup, _ = fake
    service = Service(replace(config, dataset=customer_dataset, demo=True), 'p01', clock=lambda: NOW)
    plan, _ = service.plan()
    reminder = next(item for item in plan.meeting_reminders if 'Облако Плюс' in item.task_title)
    monkeypatch.setattr(agent, 'MAX_ACTIONS', 3)
    setup(actions=[
        {'kind': 'suggest_reply', 'mail_id': 'm015'},
        {'kind': 'remind_before_meeting', 'key': reminder.key},
        {'kind': 'suggest_reply', 'mail_id': 'unknown'},
        {'kind': 'task', 'body': 'Действие за пределами лимита'},
    ])

    reply = ask(service, 'Что стоит сделать?')

    assert [subject for _, subject, _ in reply.mail_offers] == ['Перераспределение бюджета Q1']
    assert [key for key, _ in reply.reminders] == [reminder.key]
    assert not reply.proposals
    assert 'Часть предложений недоступна' in reply.text


def test_telegram_attachment_status_split_and_scoped_callback(config, fake):
    setup, calls = fake
    setup(answer='Длинный ответ: ' + '<текст> ' * 600, pause=.15,
          actions=[{'kind': 'remember', 'body': 'Пилот начинается в декабре.'}])
    ui = agent.AgentTelegram(TelegramUI(config, AsyncMock()))
    chat = SimpleNamespace(id=123, type='private')
    message = SimpleNamespace(message_id=17, document=None, photo=[SimpleNamespace(file_id='photo', file_size=12)],
                              caption='Что на скриншоте?', text=None, voice=None)
    update = SimpleNamespace(effective_chat=chat, effective_message=message)
    status = SimpleNamespace(edit_text=AsyncMock())
    bot = AsyncMock()
    bot.send_message.return_value = status
    bot.get_file.return_value.download_as_bytearray.return_value = bytearray(b'photo fixture')
    context = SimpleNamespace(bot=bot, chat_data={})

    async def use_bot():
        with pytest.raises(ApplicationHandlerStop):
            await ui.message(update, context)
        bot.get_file.assert_awaited_once_with('photo')
        assert bot.send_chat_action.await_count >= 1
        edits = [call.args[0] for call in status.edit_text.await_args_list]
        assert edits[0] == 'Ищу в протоколах…'
        assert edits[-1].startswith('Длинный ответ: <текст>') and len(edits[-1]) <= 1900
        assert status.edit_text.await_args.kwargs == {'parse_mode': None}
        sent = bot.send_message.await_args_list
        assert sent[0].args[1] == 'Собираю данные…' and len(sent) == 4
        button = sent[-1].kwargs['reply_markup'].inline_keyboard[0][0]
        assert button.text == 'Подтвердить'
        query = SimpleNamespace(answer=AsyncMock(), edit_message_reply_markup=AsyncMock(),
                                data=button.callback_data)
        update.callback_query = query
        service = Service(config, 'p01')
        assert button.callback_data.endswith(_scope(service)) and not agent.memory_facts(service)
        chat.id = 456
        with pytest.raises(ApplicationHandlerStop):
            await ui.callback(update, context)
        assert not agent.memory_facts(service)
        chat.id = 123
        with pytest.raises(ApplicationHandlerStop):
            await ui.callback(update, context)
        assert agent.memory_facts(service)[0]['source'] == 'Telegram · сообщение #17'
        message.text = '/memory'
        with pytest.raises(ApplicationHandlerStop):
            await ui.command(update, context)
        assert 'Пилот начинается в декабре.' in bot.send_message.await_args.args[1]
        message.text = '/memory delete 1'
        with pytest.raises(ApplicationHandlerStop):
            await ui.command(update, context)
        assert not agent.memory_facts(service)

    run_async(use_bot())
    assert calls()[-1]['snapshot']['file_content'] == 'photo fixture'


def test_telegram_keeps_edit_routing_and_uses_voice_and_attachment_context(config, fake):
    _, calls = fake
    stt = AsyncMock(return_value='А какая дата?')
    ui = agent.AgentTelegram(TelegramUI(config, stt))
    chat = SimpleNamespace(id=123, type='private')
    message = SimpleNamespace(message_id=23, text='Исправь протокол', voice=None)
    update = SimpleNamespace(effective_chat=chat, effective_message=message)
    status = SimpleNamespace(edit_text=AsyncMock())
    bot = AsyncMock()
    bot.send_message.return_value = status
    bot.get_file.return_value.download_as_bytearray.return_value = bytearray('Оплата 12 декабря.'.encode())
    scope = _scope(Service(config, 'p01'))
    context = SimpleNamespace(bot=bot, chat_data={'edit': ('protocol', 1, 1, scope, 20)})

    async def use_bot():
        await ui.message(update, context)
        assert not calls()
        context.chat_data.clear()
        message.text = None
        message.document = SimpleNamespace(file_id='terms', file_name='terms.txt', file_size=20)
        with pytest.raises(ApplicationHandlerStop):
            await ui.message(update, context)
        message.document = None
        voice = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(b'voice')))
        message.voice = SimpleNamespace(file_size=5, get_file=AsyncMock(return_value=voice))
        with pytest.raises(ApplicationHandlerStop):
            await ui.message(update, context)
        stt.assert_awaited_once_with(b'voice')
        await ui.reset(update, context)
        assert 'agent_attachment' not in context.chat_data

    run_async(use_bot())
    sent, followup = [call['snapshot'] for call in calls()]
    assert sent['question']['question'].startswith('Кратко опиши вложение')
    assert followup['question']['question'] == 'А какая дата?'
    assert followup['file_content'] == sent['file_content'] == 'Оплата 12 декабря.'


def test_application_registers_agent_routes_before_normal_edit_handlers(config):
    application = agent.build_application(config, AsyncMock())
    commands = [handler.commands for handler in application.handlers[-1] if hasattr(handler, 'commands')]
    assert {'ask', 'memory'} in commands and {'reset'} in commands
    assert application.handlers[0]
