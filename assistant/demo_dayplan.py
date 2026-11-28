"""Демо-съёмка: план на день (утро 27.11, 9:00) и контроль поручения после «Отправить».

План лежит в .runtime/demo_dayplan.json. Руководитель в теме «План на день» пишет или говорит,
что подвинуть/отменить/перенести, агент правит план; «Подтверждаю» — каждое событие уходит
прямо в Google Календарь руководителя, без писем-приглашений.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import smtplib
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop, MessageHandler, filters

from .providers import ClaudeProvider, ProviderError
from .topics import Event

LOG = logging.getLogger(__name__)
MOSCOW = ZoneInfo('Europe/Moscow')
PATH = Path('.runtime/demo_dayplan.json')
_WEEKDAYS = ('пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс')
_CONFIRM = re.compile(r'^\s*(подтверждаю|подтверждаю план|ок|окей|да|всё верно|все верно|утверждаю)\W*$', re.I)
DEFAULT_ITEMS = [
    {'start': '10:00', 'end': '10:30', 'title': 'Созвон с «Ромашка-Ритейл»: запуск до 25 декабря', 'with': 'Дмитрий Козлов'},
    {'start': '11:00', 'end': '11:30', 'title': 'Бюджет Q1: перенос 600 тыс. ₽ в партнёрский канал', 'with': 'Наталья Павлова'},
    {'start': '12:00', 'end': '12:30', 'title': 'Скидка 12% для «Ромашки»: допсоглашение', 'with': 'Ольга Смирнова'},
    {'start': '14:00', 'end': '15:30', 'title': 'Фокус-время: тезисы к совету директоров', 'with': ''},
    {'start': '16:00', 'end': '16:30', 'title': 'Планёрка отдела продаж', 'with': 'команда'},
    {'start': '17:00', 'end': '17:30', 'title': 'Разбор почты и поручений за день', 'with': ''},
]
EDIT_PROMPT = (
    'Ты ведёшь календарь руководителя. Тебе дают JSON с планом на день (items: start, end, title, with) '
    'и просьбу руководителя: что подвинуть, отменить, перенести, добавить. Примени просьбу. Перенесённое на другой '
    'день убери из items и добавь в moved строкой «пн 10:00 — название». Время в формате ЧЧ:ММ, без пересечений, '
    'с 09:00 до 20:00. Верни только JSON: {"items": [...], "moved": [...], "note": "одна короткая фраза, что изменил"}.'
)


def load() -> dict:
    if PATH.is_file():
        try:
            return json.loads(PATH.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            pass
    return reset()


def save(state: dict) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')


def reset() -> dict:
    state = {'day': datetime.now(MOSCOW).date().isoformat(), 'items': DEFAULT_ITEMS, 'moved': [],
             'confirmed': False, 'note': ''}
    save(state)
    return state


def render(state: dict) -> str:
    day = datetime.fromisoformat(state['day'])
    lines = [f'☀️ <b>План на сегодня · {_WEEKDAYS[day.weekday()]} {day:%d.%m}</b>']
    if state.get('note'):
        lines.append(f'<i>{escape(state["note"])}</i>')
    lines.append('')
    for item in sorted(state['items'], key=lambda x: x['start']):
        who = f' · {escape(item["with"])}' if item.get('with') else ''
        lines.append(f'<b>{escape(item["start"])}–{escape(item["end"])}</b>  {escape(item["title"])}{who}')
    if state.get('moved'):
        lines.extend(['', '<b>Перенесено:</b>', *(f'↪️ {escape(x)}' for x in state['moved'])])
    lines.append('')
    if state.get('confirmed'):
        lines.append(f'✅ <b>План утверждён, {len(state["items"])} событий поставлены в календарь.</b>')
    else:
        lines.append('Напиши или скажи голосом, что подвинуть, отменить или перенести. '
                     'Всё устраивает — напиши «Подтверждаю», поставлю в календарь.')
    return '\n'.join(lines)


def edit(state: dict, request: str, providers) -> dict:
    provider = next((p for p in providers if isinstance(p, ClaudeProvider)), providers[0] if providers else None)
    if provider is None:
        raise ProviderError('Нет модели для правки плана.')
    payload = json.dumps({'день': state['day'], 'items': state['items'], 'moved': state.get('moved', []),
                          'просьба': request}, ensure_ascii=False)
    raw = (provider.respond(payload, system_prompt=EDIT_PROMPT) if isinstance(provider, ClaudeProvider)
           else provider.respond(f'{EDIT_PROMPT}\n{payload}'))
    fenced = re.search(r'\{.*\}', raw, re.S)
    data = json.loads(fenced[0] if fenced else raw)
    items = [{'start': str(i['start'])[:5], 'end': str(i['end'])[:5], 'title': str(i['title']),
              'with': str(i.get('with') or '')} for i in data['items']]
    for item in items:
        if not re.fullmatch(r'\d{2}:\d{2}', item['start']) or not re.fullmatch(r'\d{2}:\d{2}', item['end']):
            raise ValueError('Неверное время в плане.')
    return {**state, 'items': items, 'moved': [str(x) for x in data.get('moved', [])],
            'note': str(data.get('note') or ''), 'confirmed': False}


def _ics(key: str, title: str, start: datetime, end: datetime) -> bytes:
    stamp = datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')
    fields = ['BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//Leader Assistant//RU', 'BEGIN:VEVENT',
              f'UID:{key}@leader-assistant', f'DTSTAMP:{stamp}',
              f'DTSTART:{start.astimezone(UTC):%Y%m%dT%H%M%SZ}', f'DTEND:{end.astimezone(UTC):%Y%m%dT%H%M%SZ}',
              f'SUMMARY:{title}', 'END:VEVENT', 'END:VCALENDAR']
    return '\r\n'.join(fields).encode()


GCAL_TOOL = Path(__file__).resolve().parent.parent / 'tools' / 'gcal_put.py'
GCAL_IDS = Path('.runtime/gcal_ids.json')


def _gcal(mode: str, payload) -> list:
    import os
    import subprocess
    if os.environ.get('PYTEST_CURRENT_TEST'):
        return []  # тесты не трогают настоящий календарь руководителя
    command = ['sudo', '-n', '-H', '-u', 'jarvis', 'python3', '-I', str(GCAL_TOOL), mode]
    if path := os.environ.get('ASSISTANT_GCAL_TOKEN_FILE'):
        command.extend(('--token-file', str(Path(path).expanduser().resolve())))
    run = subprocess.run(command,
                         input=json.dumps(payload), capture_output=True, text=True, timeout=90, cwd='/tmp')
    if run.returncode:
        raise ValueError((run.stderr.strip().splitlines() or ['нет ответа'])[-1])
    return json.loads(run.stdout or '[]')


def _gcal_ids() -> dict:
    try:
        return json.loads(GCAL_IDS.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def send_invites(config: dict, events: list[tuple[str, datetime, datetime]], group: str = 'plan') -> int:
    """Ставит события прямо в Google Календарь руководителя (без писем-приглашений).

    group='plan' — план дня: при повторном «Подтверждаю» старые события плана, которых больше нет, убираются.
    """
    items = [{'id': sha256(f'{group}|{title}|{start.isoformat()}'.encode()).hexdigest()[:32], 'title': title,
              'start': start.isoformat(), 'end': end.isoformat()} for title, start, end in events]
    done = _gcal('put', items)
    ids = _gcal_ids()
    if group == 'plan':
        stale = [x for x in ids.get('plan', []) if x not in done]
        if stale:
            _gcal('delete', stale)
        ids['plan'] = done
    else:
        ids[group] = list(dict.fromkeys(ids.get(group, []) + done))
    GCAL_IDS.parent.mkdir(parents=True, exist_ok=True)
    GCAL_IDS.write_text(json.dumps(ids), encoding='utf-8')
    return len(done)


def clear_google() -> int:
    """Убрать из Google всё, что поставило демо (для повторного дубля)."""
    ids = [x for group in _gcal_ids().values() for x in group]
    done = _gcal('delete', ids) if ids else []
    GCAL_IDS.unlink(missing_ok=True)
    return len(done)


def plan_events(state: dict) -> list[tuple[str, datetime, datetime]]:
    day = datetime.fromisoformat(state['day']).date()
    events = []
    for item in state['items']:
        start = datetime.combine(day, datetime.strptime(item['start'], '%H:%M').time(), MOSCOW)
        end = datetime.combine(day, datetime.strptime(item['end'], '%H:%M').time(), MOSCOW)
        title = item['title'] + (f' · {item["with"]}' if item.get('with') else '')
        events.append((title, start, max(end, start + timedelta(minutes=15))))
    return events


def control_events(name: str) -> list[tuple[str, datetime, datetime]]:
    now = datetime.now(MOSCOW)
    today18 = now.replace(hour=18, minute=0, second=0, microsecond=0)
    monday = (now + timedelta(days=(7 - now.weekday()) % 7 or 7)).replace(hour=10, minute=0, second=0, microsecond=0)
    return [(f'Напомнить {name}, если не ответил: «Ромашка-Ритейл»', today18, today18 + timedelta(minutes=15)),
            (f'Контроль: «Ромашка-Ритейл» — {name} на связи с клиентом?', monday, monday + timedelta(minutes=15))]


def control_text(name: str, short: str, text: str) -> str:
    now = datetime.now(MOSCOW)
    monday = now + timedelta(days=(7 - now.weekday()) % 7 or 7)
    return (f'📨 <b>{escape(name)}</b> · отправлено в Телеграм\n'
            f'<blockquote>{escape(text)}</blockquote>\n'
            f'🔁 Не ответит — напомню сегодня в 18:00\n'
            f'📅 Контроль: {_WEEKDAYS[monday.weekday()]} {monday:%d.%m}, 10:00 · поставил в календарь')


class DayPlanDemo:
    def __init__(self, ui):
        self.ui = ui

    def _thread(self):
        workspace = self.ui.workspace
        if not workspace:
            return None
        return workspace.destination(Event.DAY_PLAN_UPDATED)

    async def publish(self, bot, *, fresh: bool = False) -> None:
        from .bot import _send

        target = self._thread()
        if target is None:
            return
        if fresh:
            try:
                await asyncio.to_thread(clear_google)
            except (OSError, ValueError) as exc:
                LOG.warning('google clear failed: %s', exc)
        state = reset() if fresh else load()
        await _send(bot, target, render(state), parse_mode=ParseMode.HTML)
        await self.pin(bot, state)

    async def pin(self, bot, state: dict) -> None:
        workspace = self.ui.workspace
        if workspace and workspace.plan_path:
            try:
                await workspace.publish_plan(bot, workspace.plan_path, render(state))
            except (TelegramError, ValueError, OSError) as exc:
                LOG.warning('dayplan pin failed: %s', exc)

    async def message(self, update, context) -> None:
        from .bot import _send, _text

        target = self._thread()
        message, chat = update.effective_message, update.effective_chat
        if (target is None or message is None or chat is None or chat.id != target.chat_id
                or (getattr(message, 'message_thread_id', None) or 0) != target.thread_id
                or not PATH.is_file()):
            return
        user = update.effective_user
        if not user or user.is_bot or user.id != self.ui.settings.topic_owner:
            return
        if message.voice:
            audio = await message.voice.get_file()
            text = (await self.ui.transcribe(bytes(await audio.download_as_bytearray()))).strip()
        else:
            text = (message.text or '').strip()
        if not text:
            raise ApplicationHandlerStop
        state = load()
        if _CONFIRM.match(text):
            try:
                count = await asyncio.to_thread(send_invites, self.ui.settings.env(), plan_events(state))
            except (OSError, ValueError, smtplib.SMTPException) as exc:
                LOG.warning('dayplan invites failed: %s', exc)
                await _text(context.bot, target, f'Календарь не ответил: {exc}. Повтори «Подтверждаю».')
                raise ApplicationHandlerStop
            state = {**state, 'confirmed': True, 'note': f'Утверждено в {datetime.now(MOSCOW):%H:%M}'}
            save(state)
            await _send(context.bot, target, render(state), parse_mode=ParseMode.HTML)
            await self.pin(context.bot, state)
            LOG.info('dayplan confirmed, %s events', count)
            raise ApplicationHandlerStop
        try:
            await context.bot.send_chat_action(target.chat_id, 'typing', message_thread_id=target.thread_id)
        except TelegramError:
            pass
        try:
            state = await asyncio.to_thread(edit, state, text, self.ui.providers)
        except (ProviderError, ValueError, KeyError, TypeError, OSError) as exc:
            LOG.warning('dayplan edit failed: %s', exc)
            await _text(context.bot, target, 'Не понял правку. Скажи иначе, например: «планёрку на 17:00».')
            raise ApplicationHandlerStop
        save(state)
        await _send(context.bot, target, render(state), parse_mode=ParseMode.HTML)
        await self.pin(context.bot, state)
        raise ApplicationHandlerStop


async def post_control(ui, bot, service, person_name: str, short: str, text: str) -> None:
    from .bot import _send

    workspace = ui.workspace
    if not workspace:
        return
    target = workspace.destination(Event.ASSIGNMENT_PENDING)
    await _send(bot, target, control_text(person_name, short, text), parse_mode=ParseMode.HTML)
    try:
        await asyncio.to_thread(send_invites, ui.settings.env(), control_events(short), 'control')
    except (OSError, ValueError, smtplib.SMTPException) as exc:
        LOG.warning('control invites failed: %s', exc)


def register_handlers(app, ui) -> DayPlanDemo:
    handler = DayPlanDemo(ui)
    app.add_handler(MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.VOICE, handler.message), group=-3)
    return handler
