"""Drive the demo meeting, assignment and mail flows without a second human."""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import logging
import os
import re
import secrets
import sys
import tempfile
import traceback
import wave
from contextlib import suppress
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from telegram import Update
from telegram.error import BadRequest
from telegram.request import HTTPXRequest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from assistant import meeting_assignment_telegram as assignments_ui
from assistant.bot import build_application
from assistant.delivery import artifact_id, materialize
from assistant.mail_flow import MailFlow
from assistant.meeting_assignments import ABSENT_SOURCE, MeetingAssignments, Plan
from assistant.meeting_promises import CLOSING_REPLY
from assistant.meeting_services import SAMPLE_RATE, Voice
from assistant.models import normalize
from assistant.morning import telegram_visible_text
from assistant.process_lock import process_lock
from assistant.profile_store import atomic_write
from assistant.registry import WRAPUP_SOURCE_PREFIX
from assistant.service import Service
from assistant.settings import Settings
from assistant.topics import Event, Topic, Workspace
from assistant.voice import Deepgram

TITLE = 'Внедрение ИИ-агентов'
AVATAR = 'assistant/static/avatar_ivan'
CHROMIUM = Path('/home/max/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome')
PHRASES = (
    'Коллеги, добрый день. Сегодня с нами агент Ивана Петрова.',
    'Мы решили запускать пилот по внедрению ИИ-агентов.',
    'Открытый вопрос — выбрать локальную или российскую модель.',
    'До выбора модели проверим, как обеспечить безопасность данных.',
    'Агент Ивана, что думаете?',
    'Агент Ивана, всё подтверждаете?',
)
ORDER = (
    'Дмитрию Козлову — сравнить локальную и российскую модели. '
    'Сергею Морозову — обзвонить партнёров и узнать, как у них устроено внедрение. '
    'Павлу Егорову — описать требования безопасности. '
    'Встречаемся в понедельник в одиннадцать утра.'
)
EMPLOYEE_REPLY = 'Партнёры ответили, собираю детали.'
DM = 8661860583
TEAM = 78
LIMIT = 180


class RehearsalError(RuntimeError):
    pass


def require(condition, message: str) -> None:
    if not condition:
        raise RehearsalError(message)


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def elapsed(start: float) -> float:
    return round(asyncio.get_running_loop().time() - start, 3)


class Report:
    def __init__(self, output: Path, args):
        stamp = datetime.now(UTC).strftime('%Y%m%dT%H%M%S.%fZ')
        self.base = output / f'rehearsal-{stamp}'
        self.data = {
            'started_at': utc_now(), 'mode': 'telegram' if args.skip_meeting else 'full',
            'limit_seconds': LIMIT, 'steps': [],
        }

    async def step(self, name, action):
        row = {'name': name}
        self.data['steps'].append(row)
        start = asyncio.get_running_loop().time()
        print(f'→ {name}', flush=True)
        try:
            result = await action(row)
            row['status'] = 'ГОТОВО'
            return result if result is not None else True
        except RehearsalError as exc:
            row.update(status='ОШИБКА', error=str(exc))
        except Exception as exc:
            location = traceback.extract_tb(exc.__traceback__)[-1]
            row.update(status='ОШИБКА', error=f'{type(exc).__name__} ({Path(location.filename).name}:{location.lineno})')
        finally:
            row['seconds'] = elapsed(start)
            self.write()
            print(f"{row.get('status', 'ПРЕРВАНО')} · {row['seconds']:.2f} с", flush=True)
        return None

    def skip(self, name, reason):
        self.data['steps'].append({'name': name, 'status': 'ПРОПУЩЕНО', 'причина': reason})

    def block(self, name, reason):
        self.data['steps'].append({'name': name, 'status': 'ОШИБКА', 'error': reason})

    def write(self):
        json_path = Path(f'{self.base}.json')
        md_path = Path(f'{self.base}.md')
        atomic_write(json_path, (json.dumps(self.data, ensure_ascii=False, indent=2) + '\n').encode())
        lines = ['# Репетиция', '', f"Начало · {self.data['started_at']}", f"Режим · {self.data['mode']}", '']
        for step in self.data['steps']:
            lines.append(f"## {step.get('status', 'ПРЕРВАНО')} · {step['name']}")
            lines.append('')
            if 'seconds' in step:
                lines.append(f"Длительность · {step['seconds']:.2f} с")
            if 'error' in step:
                lines.append(step['error'])
            if 'причина' in step:
                lines.append(step['причина'])
            if step.get('viewer'):
                lines.extend(('', 'Что видит или слышит зритель', ''))
                for text in step['viewer']:
                    lines.extend(f'> {line}' for line in text.splitlines())
                    lines.append('')
            for key, value in step.get('measurements', {}).items():
                lines.extend(('', f'- {key} · {value}'))
            lines.append('')
        if 'scenario' in self.data:
            timing = self.data['scenario']
            score = timing['seconds']
            comparison = f'{score:.2f} с из {LIMIT} с.' if score is not None else f'Лимит · {LIMIT} с.'
            lines.extend(('## Лимит видео', '', comparison,
                          timing['description'], ''))
        atomic_write(md_path, '\n'.join(lines).encode())


async def poll(read, timeout: float, problem: str):
    end = asyncio.get_running_loop().time() + timeout
    while True:
        if result := await read():
            return result
        remaining = end - asyncio.get_running_loop().time()
        require(remaining > 0, problem)
        await asyncio.sleep(min(.4, remaining))


def make_host_wav(path: Path, clips: list[bytes], reply_pause: float) -> list[dict]:
    require(len(clips) == len(PHRASES), 'Нужен WAV для каждой реплики ведущего.')
    cues = []
    position = 0
    with wave.open(str(path), 'wb') as output:
        output.setparams((1, 2, SAMPLE_RATE, 0, 'NONE', 'not compressed'))
        for index, (text, clip) in enumerate(zip(PHRASES, clips, strict=True)):
            pause = 1.0 if index == 0 else reply_pause if index == len(PHRASES) - 1 else .42
            output.writeframes(b'\0\0' * round(SAMPLE_RATE * pause))
            position += round(SAMPLE_RATE * pause)
            start = position
            with wave.open(io.BytesIO(clip), 'rb') as source:
                require((source.getnchannels(), source.getsampwidth(), source.getframerate()) == (1, 2, SAMPLE_RATE),
                        'SpeechKit должен вернуть моно WAV PCM 16 бит, 16 кГц.')
                audio = source.readframes(source.getnframes())
            require(bool(audio), 'SpeechKit вернул пустую реплику.')
            output.writeframes(audio)
            position += len(audio) // 2
            cues.append({'text': text, 'start': start / SAMPLE_RATE, 'end': position / SAMPLE_RATE})
        output.writeframes(b'\0\0' * SAMPLE_RATE)
    return cues


async def command(*argv, timeout=25, check=True):
    process = await asyncio.create_subprocess_exec(
        *map(str, argv), cwd=ROOT, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError):
        with suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise
    if check:
        require(process.returncode == 0, f'Команда {Path(argv[0]).name} завершилась с кодом {process.returncode}.')
    return process.returncode, stdout


class Avatar:
    def __init__(self, args, output: Path, run_id: str):
        self.args = args
        self.recording = output / run_id
        self.unit = f'hack7-rehearsal-{run_id[:12]}.service'
        self.started = False

    async def launch(self):
        args = self.args
        code, _ = await command(
            'sudo', '-n', 'systemd-run', f'--unit={self.unit}', f'--uid={args.avatar_user}',
            f'--gid={args.avatar_user}', '-p', f'WorkingDirectory={ROOT}', '-p', 'RuntimeMaxSec=300',
            '-p', 'TimeoutStopSec=45', '-E', f'HOME={args.avatar_home}',
            '-E', f'PATH={args.avatar_home}/.local/bin:/usr/local/bin:/usr/bin:/bin',
            ROOT / '.venv/bin/python', '-u', '-m', 'assistant.meeting', 'run', args.url,
            '--avatar', AVATAR, '--name', 'ИИ-агент Ивана Петрова', '--chromium', args.chromium,
            '--profile', 'profiles/ivan_petrov.yaml', '--demo', '--memory-db', self.recording.parent / 'memory.db',
            '--title', TITLE, '--leader', 'Ивана Петрова', '--leader-absent', '--questions', '2',
            '--keyterm', 'Агент', '--keyterm', 'Дмитрий', '--keyterm', 'Сергей', '--keyterm', 'Павел',
            '--output', self.recording.parent, '--recording-id', self.recording.name,
            '--join-timeout', '60', '--seconds', '135', check=False,
        )
        require(code == 0, 'Не удалось запустить временную службу аватара через sudo -n systemd-run.')
        self.started = True

    async def read(self, name: str) -> str:
        path = self.recording / name
        try:
            return path.read_text(encoding='utf-8')
        except FileNotFoundError:
            return ''
        except PermissionError:
            code, data = await command('sudo', '-n', '-u', self.args.avatar_user, 'cat', '--', path, check=False)
            return data.decode() if code == 0 else ''

    async def turns(self) -> list[dict]:
        lines = await self.read('turns.jsonl')
        return [json.loads(line) for line in lines.splitlines() if line.endswith('}')]

    async def transcript(self):
        text = await self.read('transcript.json')
        return json.loads(text) if text else None

    async def stop(self):
        if not self.started:
            return
        _, state = await command('systemctl', 'is-active', self.unit, check=False)
        if state.strip() in (b'active', b'activating', b'deactivating'):
            await command('sudo', '-n', 'systemctl', 'stop', self.unit, timeout=55)

    async def retire_outbox(self):
        path = self.recording / 'telegram-approval.json'
        try:
            path.unlink(missing_ok=True)
        except PermissionError:
            await command('sudo', '-n', '-u', self.args.avatar_user, 'rm', '-f', '--', path)


def assess_meeting(turns: list[dict], transcript: dict) -> None:
    require(not transcript['error'], 'Агент сохранил расшифровку с ошибкой. Подробности в отчёте.')
    audience = normalize(' '.join(seg['text'] for seg in transcript['segments'] if seg['speaker'] != 'Агент'))
    require(all(re.search(pattern, audience) for pattern in (r'пилот|запуск', r'локальн', r'российск', r'безопасн')),
            'Расшифровка не подтверждает решение, выбор моделей и безопасность.')
    closing = next((turn for turn in reversed(turns) if turn['kind'] == 'close'), None)
    require(closing and normalize(closing['answer']) == normalize(CLOSING_REPLY), 'Пропущено подтверждение в конце встречи.')
    middle = next((turn for turn in turns if turn['kind'] == 'dialog' and 'дума' in normalize(turn['question'])), None)
    require(middle, 'Нет озвученного ответа на «Агент Ивана, что думаете?».')
    require(re.search(r'модел|пилот|безопас|данны|локальн|российск|сравн|рис[кч]', normalize(middle['answer'])),
            'Ответ на вопрос ведущего не содержит ни одной темы обсуждения.')
    require(middle['audio_end'] <= closing['question_start'], 'Ответ по ходу встречи наложился на следующую реплику.')


async def play_meeting(row, args, avatar: Avatar, wav: Path, cues: list[dict], timeline: dict):
    from playwright.async_api import async_playwright

    from assistant.meeting import (disconnect, enable_devices, join_room, media_frame, portrait_script,
                                   room_url, visible, buttons)

    room_url(args.url)
    row['viewer'] = [cue['text'] for cue in cues]
    row['measurements'] = {'WAV-реплики и смещения': cues, 'служба аватара': avatar.unit,
                           'каталог записи': str(avatar.recording)}
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            executable_path=args.chromium, headless=True, args=[
                '--use-fake-device-for-media-stream',
                f'--use-file-for-fake-audio-capture={wav}%noloop',
                '--autoplay-policy=no-user-gesture-required', '--mute-audio',
                '--disable-background-timer-throttling', '--disable-renderer-backgrounding',
            ],
        )
        try:
            context = await browser.new_context(locale='ru-RU', permissions=['camera', 'microphone'])
            await context.add_init_script(portrait_script(ROOT / AVATAR, True, file_microphone=True))
            page = await context.new_page()
            host = SimpleNamespace(url=args.url, join_timeout=60, manual_join=False)
            joining = asyncio.create_task(join_room(page, host, 'Максим', asyncio.Event()))
            try:
                # Connecting both clients concurrently also works in rooms that wait for a second participant.
                await avatar.launch()
                row['avatar_started'] = True
                await joining
                await enable_devices(page, camera=False)
                off = await visible(buttons(page, re.compile(r'^Выключить камеру$', re.I)))
                if off and await off.is_enabled():
                    await off.click(timeout=2000)
                await media_frame(page).wait_for_function('() => window.meetingMedia.status().sendingAudio',
                                                           timeout=15_000)

                async def ready():
                    return next((event['kind'] for event in await avatar.turns()
                                 if event['kind'] in ('intro_done', 'intro_unavailable')), None)

                intro = await poll(ready, 65, 'Аватар не закончил вступление. Проверьте журнал службы из отчёта.')
                row['intro'] = intro
                timeline['started'] = asyncio.get_running_loop().time()
                events = await avatar.turns()
                if first := next((event for event in events if event['kind'] == 'intro'), None):
                    since_greeting = datetime.now(UTC) - datetime.fromisoformat(first['started_at'])
                    timeline['started'] -= max(0, since_greeting.total_seconds())
                await media_frame(page).evaluate('() => window.meetingMedia.startFileMicrophone()')

                async def closed():
                    turns = await avatar.turns()
                    return turns if any(event['kind'] == 'close' for event in turns) else None

                try:
                    await poll(closed, cues[-1]['end'] + 30, 'Аватар не озвучил финальное подтверждение.')
                    # Let the last RTP packets reach the host before leaving the room.
                    await asyncio.sleep(.8)
                finally:
                    row['turns'] = await avatar.turns()
            finally:
                if not joining.done():
                    joining.cancel()
                await asyncio.gather(joining, return_exceptions=True)
                with suppress(Exception):
                    await disconnect(page)
        finally:
            await browser.close()


def read_json_fixture(path: Path):
    return json.loads(path.read_text(encoding='utf-8'))


class RehearsalRequest(HTTPXRequest):
    def __init__(self, run_id: str):
        super().__init__(connect_timeout=15, read_timeout=30, write_timeout=30, pool_timeout=15)
        self.callback_prefix = f'rehearsal-{run_id}-'
        self.history = []
        self.latest = {}
        self.created = set()

    async def do_request(self, url, method, request_data=None, **kwargs):
        action = url.rsplit('/', 1)[-1]
        params = request_data.parameters if request_data else {}
        if action == 'answerCallbackQuery' and params.get('callback_query_id', '').startswith(self.callback_prefix):
            return 200, b'{"ok":true,"result":true}'
        status, payload = await super().do_request(url, method, request_data=request_data, **kwargs)
        if action not in ('sendMessage', 'editMessageText', 'editMessageReplyMarkup'):
            return status, payload

        data = json.loads(payload)
        message = data.get('result')
        # A reset can reproduce the existing board exactly. Telegram confirms the rendered content in this case.
        if action == 'editMessageText' and status == 400 and 'message is not modified' in data.get('description', '').lower():
            text = params['text']
            if params.get('parse_mode') == 'HTML':
                text = telegram_visible_text(text)
            message = {'chat': {'id': params['chat_id']}, 'message_id': params['message_id'],
                       'text': text, 'reply_markup': params.get('reply_markup')}
        if isinstance(message, dict) and 'message_id' in message:
            key = message['chat']['id'], message['message_id']
            self.latest[key] = message
            self.history.append((action, message))
            if action == 'sendMessage':
                self.created.add(key)
        return status, payload

    @staticmethod
    def button(message, *, label=None, prefix=None):
        keyboard = (message.get('reply_markup') or {}).get('inline_keyboard', ())
        for buttons in keyboard:
            for button in buttons:
                if (label and button.get('text') == label) or (prefix and button.get('callback_data', '').startswith(prefix)):
                    return button
        return None


class Driver:
    def __init__(self, settings, workspace, service, request):
        self.settings, self.workspace, self.service, self.request = settings, workspace, service, request
        self.app = build_application(settings, request=request, polling=False, workspace=workspace)
        self.owner = settings.topic_owner
        self.meetings = workspace.destination(Event.PROTOCOL_APPROVAL).thread_id
        self.mail = workspace.destination(Event.MAIL_APPROVAL).thread_id
        self.flow = MailFlow(service, workspace.chat_id, self.mail)
        self.serial = 1_500_000_000 + secrets.randbelow(400_000_000)
        self.errors = []
        self.mail_started = False
        self.draft = None
        self.own_draft = False
        self.used_draft = False
        self.app.add_error_handler(self.capture_error)

    async def capture_error(self, update, context):
        error = context.error
        location = traceback.extract_tb(error.__traceback__)[-1]
        self.errors.append(f'{type(error).__name__} ({Path(location.filename).name}:{location.lineno})')

    @property
    def group(self):
        return self.workspace.chat_id

    def message(self, thread, message_id, *, user=None, text=''):
        sender = self.app.bot.bot.to_dict() if user is None else {
            'id': user, 'is_bot': False, 'first_name': 'Иван' if user == self.owner else 'Максим',
        }
        return {'message_id': message_id, 'date': int(datetime.now(UTC).timestamp()), 'from': sender,
                'chat': {'id': self.group, 'type': 'supergroup', 'is_forum': True},
                'message_thread_id': thread, 'is_topic_message': True, 'text': text}

    async def process(self, **payload):
        self.serial += 1
        self.errors.clear()
        await self.app.process_update(Update.de_json({'update_id': self.serial, **payload}, self.app.bot))
        require(not self.errors, 'Ошибка обработчика Telegram · ' + ', '.join(self.errors))

    async def press(self, thread, message, data):
        await self.process(callback_query={
            'id': f'{self.request.callback_prefix}{self.serial}',
            'from': {'id': self.owner, 'first_name': 'Иван', 'is_bot': False},
            'chat_instance': 'rehearsal',
            'data': data, 'message': self.message(thread, message),
        })

    async def say(self, thread, text, *, reply=None, user=None):
        message = self.message(thread, self.serial, user=user or self.owner, text=text)
        if reply:
            message['reply_to_message'] = self.message(thread, reply)
        if text.startswith('/'):
            message['entities'] = [{'type': 'bot_command', 'offset': 0, 'length': len(text.split()[0])}]
        await self.process(message=message)

    def draft_delivery(self, *, source=None, item=None):
        with self.service.database() as db:
            MeetingAssignments(self.service)._schema(db)
            row = db.execute(
                'SELECT d.*, t.delivered_at FROM drafts d JOIN protocol_telegram_deliveries t ON t.draft_id=d.id '
                'LEFT JOIN voice_plans p ON p.protocol=d.id '
                "WHERE d.source LIKE 'leader-absent:%' AND p.protocol IS NULL AND d.status='draft' "
                'AND (? IS NULL OR d.source=?) AND (? IS NULL OR d.id=?) '
                'AND (? IS NOT NULL OR ? IS NOT NULL OR d.body LIKE ?) '
                'AND EXISTS (SELECT 1 FROM voice_protocol_messages m WHERE m.protocol=d.id AND m.chat=? AND m.thread=?) '
                'ORDER BY d.id DESC LIMIT 1',
                (source, source, item, item, source, item, f'# {TITLE}\n%', self.group, self.meetings),
            ).fetchone()
            if not row:
                return None
            messages = [msg[0] for msg in db.execute(
                'SELECT message FROM voice_protocol_messages WHERE protocol=? AND chat=? AND thread=? ORDER BY message',
                (row['id'], self.group, self.meetings),
            )]
        return {**dict(row), 'messages': messages}

    async def protocol(self, row, args, run_id):
        source = f'{ABSENT_SOURCE}{WRAPUP_SOURCE_PREFIX}{run_id}'
        if args.protocol:
            body = args.protocol.read_text(encoding='utf-8')
            staged = await asyncio.to_thread(self.service.stage_protocol, WRAPUP_SOURCE_PREFIX + run_id,
                                             body, datetime.now(UTC), (), leader_absent=True)
            self.draft, self.own_draft = staged.id, True
        if not args.skip_meeting:
            self.own_draft = True
        lookup = partial(self.draft_delivery, source=source if self.own_draft else None, item=args.protocol_id)
        if self.own_draft:
            delivery = await poll(lambda: asyncio.to_thread(lookup), args.delivery_timeout,
                                  'Служба не опубликовала протокол во «Встречах».')
        else:
            delivery = await asyncio.to_thread(lookup)
            require(delivery, 'Во «Встречах» нет опубликованного протокола без плана. Укажите --protocol FILE.')
        self.draft = delivery['id']
        row['viewer'] = ['📝 Протокол на утверждение\n' + delivery['body'], 'Кнопка «Раздать поручения»']
        delta = (datetime.fromisoformat(delivery['delivered_at']) - datetime.fromisoformat(delivery['ended_at']))
        row['measurements'] = {'до Telegram, с': round(delta.total_seconds(), 3),
                               'конец встречи, UTC': delivery['ended_at'], 'публикация, UTC': delivery['delivered_at'],
                               'ID протокола': self.draft, 'ID сообщений': delivery['messages']}
        return delivery

    async def assign(self, row, delivery):
        from assistant.bot import _scope
        from assistant.meeting_assignment_telegram import protocol_button

        contacts = await asyncio.to_thread(self.contacts)
        require(contacts == {'p03': DM, 'p05': None, 'p12': None},
                'Проверьте личную привязку p03 и отсутствие привязок p05 и p12.')
        row['viewer'] = []
        row['measurements'] = {'текст подставного ответа Иваном': ORDER}
        self.used_draft = True
        before = len(self.request.history)
        message = delivery['messages'][-1]
        button = protocol_button(delivery['id'], delivery['revision'], _scope(self.service))
        await self.press(self.meetings, message, button.callback_data)
        await self.say(self.meetings, ORDER, reply=message)
        for _, card in self.request.history[before:]:
            if card['chat']['id'] == self.group and card.get('text'):
                row['viewer'].append(card['text'])
        candidates = [(card, self.request.button(card, label='Отправить всё'))
                      for action, card in self.request.history[before:] if action == 'sendMessage']
        found = next(((card, send) for card, send in candidates if send), None)
        require(found, 'Нет карточки с кнопкой «Отправить всё».')
        card, send = found
        _, _, item, revision, _ = send['callback_data'].split(':')
        require(int(item) == self.draft, 'Карточка относится к другому протоколу.')
        plan = await asyncio.to_thread(MeetingAssignments(self.service).plan, self.draft, int(revision))
        row['measurements'].update({'следующая встреча': plan.start.isoformat(), 'контроль': plan.check.isoformat()})
        require(plan.start.weekday() == 0 and (plan.start.hour, plan.start.minute) == (11, 0),
                'Понедельник 11:00 занят или недоступен. Поручения оставлены на проверку.')
        require([task.person for task in plan.tasks] == ['p03', 'p05', 'p12'], 'Карточка содержит неожиданных исполнителей.')
        await self.press(self.meetings, card['message_id'], send['callback_data'])
        return plan

    def delivery_state(self):
        with self.service.database() as db:
            rows = [dict(row) for row in db.execute('SELECT * FROM voice_deliveries WHERE protocol=? ORDER BY rowid',
                                                     (self.draft,))]
            receipt = db.execute("SELECT * FROM voice_telegram_receipts WHERE kind='report' AND item=?",
                                 (self.draft,)).fetchone()
            artifacts = dict(db.execute("SELECT key, content FROM artifacts WHERE key IN (?, ?) AND folder='calendar'",
                                        (f'voice:{self.draft}:check', f'voice:{self.draft}:meeting')))
        return rows, dict(receipt) if receipt else None, artifacts

    async def verify(self, row, plan):
        async def all_delivered():
            rows, receipt, artifacts = await asyncio.to_thread(self.delivery_state)
            return (rows, receipt, artifacts) if len(rows) == 3 and all(r['delivered_message'] for r in rows) and receipt else None

        rows, receipt, artifacts = await poll(all_delivered, 42, 'Нет трёх подтверждений доставки и строки-отчёта.')
        row['viewer'] = []
        for task in rows:
            expected = DM if task['assignee'] == 'p03' else self.group
            prefix = '' if expected == DM else f"Кому · {task['assignee_name']}\n"
            actual = self.request.latest.get((task['delivered_chat'], task['delivered_message']))
            row['viewer'].append(actual.get('text', '') if actual else prefix + task['text'])
            require(task['delivered_chat'] == expected, f"Telegram доставил поручение {task['assignee_name']} не туда.")
            if expected == self.group:
                require(task['topic_thread'] == TEAM and (not actual or (
                    actual.get('message_thread_id') == TEAM and actual.get('text', '').startswith(prefix))),
                    f"Неверная тема или шапка сообщения для {task['assignee_name']}.")
        require(receipt['chat'] == self.group, 'Строка-отчёт доставлена вне группы.')
        actual = self.request.latest.get((receipt['chat'], receipt['message']))
        if actual:
            require(actual.get('message_thread_id') == self.meetings, 'Строка-отчёт доставлена вне темы «Встречи».')
        row['viewer'].append(actual['text'] if actual else assignments_ui._report(plan, 'в календаре'))
        require(len(artifacts) == 2, 'В очереди календаря нет двух записей.')
        paths = []
        for key, content in artifacts.items():
            path = self.service.directory / 'calendar' / f'{artifact_id(key)}.ics'
            require(path.is_file() and path.read_bytes() == content and content.count(b'BEGIN:VEVENT') == 1,
                    f'Нет корректной календарной записи {path.name}.')
            paths.append(str(path))
        row['receipts'] = rows + [receipt]
        row['measurements'] = {'записи календаря': paths, 'строка-отчёт, ID': receipt['message']}
        return next(task for task in rows if task['assignee'] == 'p05')

    async def employee(self, row, task):
        message_id = self.serial
        start = len(self.request.history)
        await self.say(TEAM, EMPLOYEE_REPLY, reply=task['delivered_message'], user=DM)
        event = f'tg:{self.group}:{message_id}'

        def read():
            with self.service.database() as db:
                return db.execute(
                    'SELECT o.*, t.stopped FROM followup_outbox o JOIN followup_tasks t USING (profile_id, task_id) '
                    "WHERE o.task_id=? AND o.kind='reply' AND o.event_key=?", (task['task'], event),
                ).fetchone()

        notice = await asyncio.to_thread(read)
        require(notice and notice['stopped'] and EMPLOYEE_REPLY in notice['text'] and 'Серёж' in notice['text'],
                'Ответ не связан с Сергеем или контроль поручения остался активен.')
        row['viewer'] = [*[m.get('text', '') for _, m in self.request.history[start:]], notice['text']]
        row['measurements'] = {'текст подставного ответа сотрудника': EMPLOYEE_REPLY}
        # Use the same delivery routine as the scheduler and its process lock.
        from assistant.followup import FollowupNotice
        if not notice['sent']:
            item = FollowupNotice(*(notice[key] for key in ('id', 'task_id', 'kind', 'recipient', 'text')))
            await assignments_ui.send_notice(self.app.bot, self.owner, self.service, item, workspace=self.workspace)
        confirmed = await asyncio.to_thread(read)
        require(confirmed and confirmed['sent'], 'Ответ записан, но обновление для Ивана не доставлено.')

    def mail_message(self, identifier):
        return self.request.latest.get((self.group, identifier))

    async def reset_mail(self):
        await self.say(self.mail, '/reset_mail_demo')
        state = await asyncio.to_thread(self.flow.state)
        board = self.mail_message(state.summary)
        require(board and '80 непрочитанных' in board.get('text', ''), 'Табло «Почта» не показало 80 непрочитанных.')
        return board

    async def review_mail(self, row):
        self.mail_started = True
        row['viewer'] = []
        board = await self.reset_mail()
        row['viewer'].append(board['text'])
        button = self.request.button(board, label='Разобрать по порядку')
        require(button, 'На табло нет кнопки «Разобрать по порядку».')
        await self.press(self.mail, board['message_id'], button['callback_data'])
        for _ in range(3):
            state = await asyncio.to_thread(self.flow.state)
            card = self.mail_message(state.queue)
            require(card and state.active, 'Почтовая карточка не появилась в теме или очередь пуста.')
            if split := self.request.button(card, prefix='l:single:'):
                await self.press(self.mail, state.queue, split['callback_data'])
                state = await asyncio.to_thread(self.flow.state)
                card = self.mail_message(state.queue)
            require(card and len(state.active) == 1, 'Очередь не показала одно письмо после нажатия.')
            button = (self.request.button(card, prefix='m:reject:') or self.request.button(card, prefix='l:later:'))
            require(button, 'Карточка не предлагает обработать письмо без рассылки.')
            row['viewer'].extend((card['text'], f"Кнопка «{button['text']}»"))
            await self.press(self.mail, state.queue, button['callback_data'])
            after = await asyncio.to_thread(self.flow.state)
            require(after.active != state.active, 'Действие с письмом не продвинуло очередь.')
        row['measurements'] = {'письма, обработанные кнопками': 3, 'табло, ID': board['message_id']}

    async def delete_messages(self, messages):
        deleted, failed = [], []
        for chat, message in sorted(messages, reverse=True):
            if chat != self.group:
                continue
            try:
                ok = await self.app.bot.delete_message(chat, message)
            except BadRequest as exc:
                ok = 'message to delete not found' in str(exc).lower()
            except Exception:
                ok = False
            (deleted if ok else failed).append(message)
        return deleted, failed

    def retire_assignments(self, run_id):
        service = self.service
        messages = set()
        with service.database() as db:
            MeetingAssignments(service)._schema(db)
            with db:
                db.execute('BEGIN IMMEDIATE')
                item = self.draft
                if self.own_draft:
                    found = db.execute('SELECT id FROM drafts WHERE source=?',
                                       (f'{ABSENT_SOURCE}{WRAPUP_SOURCE_PREFIX}{run_id}',)).fetchone()
                    item = found['id'] if found else None
                    if item is not None:
                        messages.update(tuple(row) for row in db.execute(
                            'SELECT chat, message FROM voice_protocol_messages WHERE protocol=?', (item,),
                        ))
                        db.execute('DELETE FROM voice_protocol_messages WHERE protocol=?', (item,))
                        # Keep the primary key reserved for any buttons still cached by Telegram clients.
                        db.execute("UPDATE drafts SET source=?, status='approved', announced=1, body='' WHERE id=?",
                                   (f'rehearsal-retired:{run_id}', item))
                if item is not None and self.used_draft:
                    tasks = [row[0] for row in db.execute('SELECT task FROM voice_deliveries WHERE protocol=?', (item,))]
                    if tasks:
                        file = f'telegram/voice-assignments-{item}.txt'
                        for table in ('assignment_mentions', 'assignment_protocols', 'assignment_match_reviews'):
                            db.execute(f'DELETE FROM {table} WHERE profile_id=? AND file=?', (service.profile.id, file))
                    keys = [f'voice:{item}:check', f'voice:{item}:meeting']
                    for task in tasks:
                        notices = [row[0] for row in db.execute(
                            'SELECT id FROM followup_outbox WHERE profile_id=? AND task_id=?',
                            (service.profile.id, task),
                        )]
                        for notice in notices:
                            messages.update(tuple(row) for row in db.execute(
                                "SELECT chat, message FROM voice_telegram_receipts WHERE kind='followup' AND item=?",
                                (notice,),
                            ))
                            db.execute("DELETE FROM voice_telegram_receipts WHERE kind='followup' AND item=?", (notice,))
                            keys.append(f'followup:{notice}')
                        messages.update(tuple(row) for row in db.execute(
                            'SELECT chat, message FROM voice_reply_targets WHERE task=?', (task,),
                        ))
                        db.execute('DELETE FROM voice_reply_targets WHERE task=?', (task,))
                        for table in ('followup_tasks', 'followup_outbox'):
                            db.execute(f'DELETE FROM {table} WHERE profile_id=? AND task_id=?',
                                       (service.profile.id, task))
                        keys.append(f'{task}:mail')
                    messages.update(tuple(row) for row in db.execute(
                        "SELECT chat, message FROM voice_telegram_receipts WHERE kind='report' AND item=?", (item,),
                    ))
                    db.execute("DELETE FROM voice_telegram_receipts WHERE kind='report' AND item=?", (item,))
                    for table in ('voice_deliveries', 'voice_plans'):
                        db.execute(f'DELETE FROM {table} WHERE protocol=?', (item,))
                    for key in keys:
                        artifact = db.execute('SELECT folder FROM artifacts WHERE key=?', (key,)).fetchone()
                        if artifact and artifact['folder'] == 'outbox':
                            db.execute('INSERT OR IGNORE INTO retired_mail_artifacts VALUES (?)', (key,))
                        elif artifact and artifact['folder'] == 'calendar':
                            (service.directory / 'calendar' / f'{artifact_id(key)}.ics').unlink(missing_ok=True)
                        db.execute('DELETE FROM artifacts WHERE key=?', (key,))
            materialize(db, service.directory)
        return messages

    def contacts(self):
        with self.service.database() as db:
            MeetingAssignments(self.service)._schema(db)
            contacts = dict(db.execute('SELECT person, telegram_chat_id FROM voice_people'))
        contacts.update({profile: chat for chat, profile in self.settings.chats().items()})
        return {person: contacts.get(person) for person in ('p03', 'p05', 'p12')}

    async def cleanup(self, row, run_id, avatar):
        failures = []
        messages = set()
        board = None
        # Retire the producer input and draft together, so the scheduler cannot import the recording again.
        if self.own_draft or self.used_draft:
            try:
                publication = self.service.directory / '.meeting-publication.lock'
                async with process_lock(publication), assignments_ui.delivery_lock(self.service):
                    if avatar:
                        await avatar.retire_outbox()
                    messages.update(await asyncio.to_thread(self.retire_assignments, run_id))
            except Exception as exc:
                failures.append(f'Поручения и протокол · {type(exc).__name__}')
        if self.mail_started:
            try:
                board = await self.reset_mail()
                async with self.workspace.guard_mail():
                    state = await asyncio.to_thread(self.flow.state)
                    if (self.group, state.queue) in self.request.created:
                        await asyncio.to_thread(self.flow.update, queue=None)
                row['viewer'] = [board['text']]
            except Exception as exc:
                failures.append(f'Сброс почты · {type(exc).__name__}')
        messages.update(self.request.created)
        if board:
            # A newly created pinned summary becomes the normal 80-unread board.
            messages.discard((self.group, board['message_id']))
        deleted, failed = await self.delete_messages(messages)
        row['measurements'] = {'удалённые сообщения группы': deleted, 'не удалились': failed}
        try:
            contacts = await asyncio.to_thread(self.contacts)
            require(contacts == {'p03': DM, 'p05': None, 'p12': None}, 'Распределение привязок изменилось.')
        except Exception as exc:
            failures.append(f'Проверка привязки Дмитрия · {type(exc).__name__}')
        if failed:
            failures.append('Не удалены сообщения Telegram ' + ', '.join(map(str, failed)))
        require(not failures, '. '.join(failures))


async def settings_for_run():
    settings = Settings.load(demo=True)
    require(settings.topics and settings.topics.is_file(), 'Нет файла тем демогруппы.')
    workspace = Workspace.load(settings.topics)
    if workspace.team is None:
        path = workspace.plan_path.with_name(f'telegram-team-{workspace.chat_id}.json')
        require(path.is_file(), 'Бот ещё не сохранил тему «Команда».')
        workspace.threads[Topic.TEAM.value] = read_json_fixture(path)['thread']
    require(workspace.team.thread_id == TEAM and TEAM not in (
        workspace.thread_id(Event.MAIL_APPROVAL), workspace.thread_id(Event.PROTOCOL_APPROVAL),
    ), 'Ожидалась тема «Команда» с thread_id 78.')
    profile = settings.chats().get(settings.topic_owner)
    require(profile == settings.dataset_profile == 'p01', 'Владелец группы должен быть Иваном (p01).')
    service = Service(settings, profile)
    return settings, workspace, service


async def voice_check(row, args, settings, directory, synthesizer):
    path = args.ogg or directory / 'order.ogg'
    if not args.ogg:
        wav = directory / 'order.wav'
        await asyncio.to_thread(wav.write_bytes, await asyncio.to_thread(synthesizer.say, ORDER))
        await command('ffmpeg', '-nostdin', '-v', 'error', '-i', wav, '-c:a', 'libopus', '-b:a', '32k', path)
    audio = path.read_bytes()
    require(audio.startswith(b'OggS'), 'Передайте готовый Ogg-файл через --ogg.')
    config = settings.env()
    text = await Deepgram(config.get('DEEPGRAM_API_KEY') or '', fallback=config.get('DEEPGRAM_API_KEY_2') or '')(audio)
    row['viewer'] = [text]
    if not args.ogg:
        normalized = normalize(text)
        require(all(term in normalized for term in ('козлов', 'морозов', 'егоров', 'понедельник')),
                'Deepgram пропустил исполнителя или день встречи.')


async def summarize_meeting(row, avatar, host_row):
    turns = await avatar.turns()
    transcript = await poll(avatar.transcript, 20, 'Агент не записал transcript.json.')
    row['viewer'] = [f"{segment['speaker'] if segment['speaker'] == 'Агент' else 'Участник'} · {segment['text']}"
                     for segment in transcript['segments']]
    row['turns'] = turns
    row['transcript'] = transcript
    row['measurements'] = {
        f"{index}. Пауза до «{event['answer']}», с": event['latency_seconds']
        for index, event in enumerate((turn for turn in turns if 'latency_seconds' in turn), 1)
    }
    if transcript.get('error'):
        row['measurements']['Ошибка записи'] = transcript['error']
    if metrics := await avatar.read('metrics.json'):
        row['measurements']['От конца встречи до файла протокола, с'] = json.loads(metrics)['end_to_protocol_seconds']
    if host_row and host_row.get('intro') == 'intro_unavailable':
        row['measurements']['Вступление аватара'] = 'недоступно'
    assess_meeting(turns, transcript)
    require(host_row and host_row.get('intro') == 'intro_done', 'Вступление аватара не прозвучало.')


async def run(args, report, directory):
    run_id = uuid4().hex
    timeline = {}
    avatar = None
    driver = None
    app_initialized = False
    synth = None

    async def connect(row):
        nonlocal driver, synth, app_initialized
        settings, workspace, service = await settings_for_run()
        driver = Driver(settings, workspace, service, RehearsalRequest(run_id))
        await driver.app.initialize()
        app_initialized = True
        key = settings.env().get('SPEECHKIT_API_KEY') or ''
        synth = Voice(None, voice=args.host_voice, speechkit_key=key, cache_dir=directory / 'speech')
        row['measurements'] = {'группа': driver.group, 'Встречи': driver.meetings, 'Почта': driver.mail, 'Команда': TEAM}
        row['mode'] = 'Подставные Update владельца и сотрудника, обычные обработчики и реальный Bot API'
        row['viewer'] = ['В группе появляются сообщения бота. Действия аккаунтов воспроизводятся через обработчики.']
        return settings

    settings = await report.step('Демогруппа и подключение Bot API', connect)
    if not settings:
        if driver:
            await driver.app.shutdown()
        return

    try:
        host_ok = True
        if args.skip_meeting:
            report.skip('Телемост и ответы агента', 'Запущена Telegram-часть по готовому протоколу.')
            timeline['started'] = asyncio.get_running_loop().time()
        else:
            avatar = Avatar(args, settings.meeting_output.resolve(), run_id)
            driver.own_draft = True
            wave_path = directory / 'host.wav'

            async def prepare(row):
                clips = [await asyncio.to_thread(synth.say, phrase) for phrase in PHRASES]
                cues = make_host_wav(wave_path, clips, args.reply_pause)
                row['measurements'] = {'голос ведущего': args.host_voice, 'последняя реплика заканчивается, с': cues[-1]['end']}
                return cues

            cues = await report.step('SpeechKit и WAV ведущего', prepare)
            if cues:
                host_ok = await report.step('Вход аватара и ведущего, разговор в Телемосте',
                                            partial(play_meeting, args=args, avatar=avatar, wav=wave_path,
                                                    cues=cues, timeline=timeline))
                host_row = report.data['steps'][-1]
                if not host_ok and avatar.started:
                    await report.step('Завершение временной службы после ошибки встречи', lambda _: avatar.stop())
                if avatar.started:
                    await report.step('Расшифровка, смысл и задержки каждого ответа',
                                      partial(summarize_meeting, avatar=avatar, host_row=host_row))
            else:
                host_ok = False
                report.block('Вход аватара и ведущего, разговор в Телемосте', 'Не подготовлен WAV ведущего.')
        delivery = None
        if args.skip_meeting or (avatar and avatar.started and (host_ok or await avatar.transcript())):
            delivery = await report.step('Протокол во «Встречах»',
                                         partial(driver.protocol, args=args, run_id=run_id))
        else:
            report.block('Протокол во «Встречах»', 'Нет завершённой записи встречи.')
        plan = await report.step('Текст Иваном, «Раздать поручения» и «Отправить всё»',
                                 partial(driver.assign, delivery=delivery)) if delivery else None
        if not delivery:
            report.block('Подтверждение поручений Иваном', 'Нет опубликованного протокола.')
        task = await report.step('Личка Дмитрия, «Команда», отчёт и две записи календаря',
                                 partial(driver.verify, plan=plan)) if plan else None
        if not plan:
            report.block('Доставка поручений и календарь', 'План не подтверждён.')
        if task:
            await report.step('Ответ Сергея в «Команде» и доставка Ивану', partial(driver.employee, task=task))
        else:
            report.block('Ответ Сергея', 'Нет проверенного сообщения поручения, на которое можно ответить.')
        mail_done = await report.step('Сброс почты, табло и разбор трёх писем кнопками', driver.review_mail)
        if 'started' in timeline:
            seconds = elapsed(timeline['started'])
            complete = mail_done and all(step['status'] != 'ОШИБКА' for step in report.data['steps'])
            if complete:
                description = ('Telegram-часть уложилась.' if args.skip_meeting else 'Сценарий уложился.') if seconds <= LIMIT else (
                    'Лимит превышен на ' + f'{seconds - LIMIT:.2f} с.')
            else:
                description = 'Сценарий выполнен частично. Замер включает ожидание до последнего шага.'
            report.data['scenario'] = {'seconds': seconds, 'complete': bool(complete), 'within_limit': seconds <= LIMIT,
                                       'description': description}
        await report.step('Отдельная проверка Ogg через Deepgram',
                          partial(voice_check, args=args, settings=settings, directory=directory, synthesizer=synth))
    finally:
        if avatar and avatar.started:
            await report.step('Завершение временной службы аватара', lambda _: avatar.stop())
        if args.cleanup and app_initialized:
            await report.step('Очистка сообщений и демо-состояния', partial(driver.cleanup, run_id=run_id, avatar=avatar))
        if app_initialized:
            await driver.app.shutdown()


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', help='Постоянная комната Яндекс Телемоста')
    parser.add_argument('--skip-meeting', action='store_true', help='Начать с готового протокола')
    protocol = parser.add_mutually_exclusive_group()
    protocol.add_argument('--protocol-id', type=int, help='ID уже опубликованного протокола в БД')
    protocol.add_argument('--protocol', type=Path, help='Готовый .md, который планировщик опубликует для этого прогона')
    parser.add_argument('--cleanup', action='store_true', help='Удалить созданные сообщения группы и восстановить демо')
    parser.add_argument('--ogg', type=Path, help='Готовая голосовая реплика для Deepgram')
    parser.add_argument('--chromium', type=Path, default=CHROMIUM)
    parser.add_argument('--host-voice', default='jane', help='Голос ведущего в SpeechKit')
    parser.add_argument('--reply-pause', type=float, default=22, help='Тишина между вопросом и финальной репликой, с')
    parser.add_argument('--delivery-timeout', type=float, default=65, help='Сколько ждать протокол в Telegram, с')
    parser.add_argument('--avatar-user', default='max')
    parser.add_argument('--avatar-home', type=Path, default=Path('/home/max'))
    args = parser.parse_args()
    if not args.skip_meeting and not args.url:
        parser.error('Укажите --url или --skip-meeting.')
    if (args.protocol_id is not None or args.protocol) and not args.skip_meeting:
        parser.error('--protocol и --protocol-id требуют --skip-meeting.')
    if not 0 < args.delivery_timeout <= 300 or not 3 <= args.reply_pause <= 60:
        parser.error('Таймаут публикации должен быть до 300 с, пауза ответа от 3 до 60 с.')
    if args.url:
        from assistant.meeting import room_url
        try:
            args.url = room_url(args.url)
        except argparse.ArgumentTypeError as exc:
            parser.error(str(exc))
    for name in ('protocol', 'ogg', 'chromium', 'avatar_home'):
        if value := getattr(args, name):
            setattr(args, name, value.resolve())
    return args


async def main(args):
    output = ROOT / 'meeting-output'
    output.mkdir(exist_ok=True)
    report = Report(output, args)
    report.write()
    try:
        async with process_lock(output / '.rehearsal.lock'):
            with tempfile.TemporaryDirectory(prefix='hack7-rehearsal-') as directory:
                await run(args, report, Path(directory))
    finally:
        report.data['finished_at'] = utc_now()
        report.data.setdefault('scenario', {'seconds': None, 'complete': False, 'within_limit': None,
                                            'description': 'Замер сценария не начался.'})
        report.write()
        print(f'{report.base}.json\n{report.base}.md', flush=True)
    failed = any(step['status'] == 'ОШИБКА' for step in report.data['steps'])
    limit_exceeded = report.data.get('scenario', {}).get('within_limit') is False
    return int(failed or limit_exceeded)


if __name__ == '__main__':
    options = arguments()
    os.chdir(ROOT)
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger('httpx').setLevel(logging.WARNING)
    raise SystemExit(asyncio.run(main(options)))
