from __future__ import annotations

import asyncio
import fcntl
import json
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from telegram import InlineKeyboardMarkup
from telegram.error import BadRequest

from .morning import telegram_visible_text
from .profile_store import atomic_write
from .process_lock import process_lock


class Topic(StrEnum):
    MAIL = 'mail'
    MEETINGS = 'meetings'
    DAY_PLAN = 'day_plan'
    TASKS = 'tasks'
    ASSISTANT = 'assistant'
    TEAM = 'team'


TOPIC_NAMES = {
    Topic.MAIL: '📬 Почта',
    Topic.MEETINGS: '📅 Встречи',
    Topic.DAY_PLAN: '🗓 План на день',
    Topic.TASKS: '✅ Поручения и контроль',
    Topic.ASSISTANT: '💬 Помощник',
    Topic.TEAM: '👥 Команда',
}


class Event(StrEnum):
    MAIL_RECEIVED = 'mail_received'
    MAIL_APPROVAL = 'mail_approval'
    AUTONOMY_REPORT = 'autonomy_report'
    MEETING_REMINDER = 'meeting_reminder'
    MEETING_WRAPUP = 'meeting_wrapup'
    PROTOCOL_APPROVAL = 'protocol_approval'
    DAY_PLAN_UPDATED = 'day_plan_updated'
    ASSIGNMENT_PENDING = 'assignment_pending'
    ASSIGNMENT_DISPATCHED = 'assignment_dispatched'
    REMINDER = 'reminder'
    ESCALATION = 'escalation'
    ASSIGNEE_REPLY = 'reply'
    CONVERSATION = 'conversation'


EVENT_TOPICS = {
    Event.MAIL_RECEIVED: Topic.MAIL,
    Event.MAIL_APPROVAL: Topic.MAIL,
    Event.AUTONOMY_REPORT: Topic.MAIL,
    Event.MEETING_REMINDER: Topic.TASKS,
    Event.MEETING_WRAPUP: Topic.MEETINGS,
    Event.PROTOCOL_APPROVAL: Topic.MEETINGS,
    Event.DAY_PLAN_UPDATED: Topic.DAY_PLAN,
    Event.ASSIGNMENT_PENDING: Topic.TASKS,
    Event.ASSIGNMENT_DISPATCHED: Topic.TASKS,
    Event.REMINDER: Topic.TASKS,
    Event.ESCALATION: Topic.TASKS,
    Event.ASSIGNEE_REPLY: Topic.TASKS,
    Event.CONVERSATION: Topic.ASSISTANT,
}


class CreatedTopic(Protocol):
    message_thread_id: int


class Message(Protocol):
    message_id: int


class ForumClient(Protocol):
    async def create_forum_topic(self, *, chat_id: int, name: str) -> CreatedTopic: ...
    async def send_message(self, *, chat_id: int, message_thread_id: int, text: str,
                           parse_mode: str | None, reply_markup: InlineKeyboardMarkup | None = None) -> Message: ...
    async def pin_chat_message(self, *, chat_id: int, message_id: int, disable_notification: bool) -> bool: ...
    async def edit_message_text(self, *, chat_id: int, message_id: int, text: str,
                                parse_mode: str | None, reply_markup: InlineKeyboardMarkup | None = None) -> object: ...


@dataclass(frozen=True)
class Destination:
    chat_id: int
    thread_id: int


@dataclass
class Workspace:
    chat_id: int
    threads: dict[str, int] = field(default_factory=dict)
    plan_message_id: int | None = None
    plan_text: str | None = None
    plan_pinned: bool = False
    plan_buttons: str | None = None
    plan_path: Path | None = field(default=None, repr=False, compare=False)
    mail_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False, compare=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if type(self.chat_id) is not int or self.chat_id >= 0:
            raise ValueError('Укажите отрицательный ID Telegram-супергруппы.')

    def snapshot(self) -> dict:
        return dict(chat_id=self.chat_id, threads=self.threads.copy(),
                    plan_message_id=self.plan_message_id, plan_text=self.plan_text, plan_pinned=self.plan_pinned,
                    plan_buttons=self.plan_buttons)

    def thread_id(self, event: Event) -> int:
        return self.threads[EVENT_TOPICS[event].value]

    def destination(self, event: Event) -> Destination:
        return Destination(self.chat_id, self.thread_id(event))

    @property
    def team(self) -> Destination | None:
        thread = self.threads.get(Topic.TEAM.value)
        return Destination(self.chat_id, thread) if thread else None

    @asynccontextmanager
    async def guard_mail(self):
        async with self.mail_lock:
            if self.plan_path is None:
                yield
            else:
                self.plan_path.parent.mkdir(parents=True, exist_ok=True)
                async with process_lock(self.plan_path.with_name(f'telegram-mail-{self.chat_id}.lock')):
                    yield

    @classmethod
    def load(cls, path: Path) -> Workspace:
        data = json.loads(path.read_text(encoding='utf-8'))
        threads = {}
        for topic, name in TOPIC_NAMES.items():
            label = name.split(' ', 1)[1]
            matches = [thread for title, thread in data['topics'].items()
                       if title == label or title.endswith(f' {label}')]
            if not matches and topic == Topic.TEAM:
                continue
            if len(matches) != 1 or type(matches[0]) is not int or matches[0] < 1:
                raise ValueError(f'Укажите один ID для темы «{label}».')
            threads[topic.value] = matches[0]
        if len(set(threads.values())) != len(threads):
            raise ValueError('У тем Telegram должны быть разные ID.')
        chat_id = data['chat_id']
        return cls(chat_id, threads, plan_path=path.parent / '.runtime' / f'telegram-plan-{chat_id}.json')

    async def ensure_team(self, client: ForumClient) -> None:
        if self.plan_path is None:
            raise ValueError('Укажите файл состояния Telegram-группы.')
        path = self.plan_path.with_name(f'telegram-team-{self.chat_id}.json')
        async with self._lock:
            if self.team:
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.with_suffix('.lock').open('a') as lock:
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        await asyncio.sleep(.05)
                    else:
                        break
                if path.is_file():
                    thread = json.loads(path.read_text(encoding='utf-8'))['thread']
                    if type(thread) is not int or thread < 1 or thread in self.threads.values():
                        raise ValueError('Некорректный ID темы «Команда» в состоянии Telegram.')
                else:
                    topic = await client.create_forum_topic(chat_id=self.chat_id, name=TOPIC_NAMES[Topic.TEAM])
                    thread = topic.message_thread_id
                    atomic_write(path, json.dumps({'thread': thread}).encode())
            self.threads[Topic.TEAM.value] = thread

    async def publish_plan(self, client: ForumClient, path: Path, text: str, *,
                           markup: InlineKeyboardMarkup | None = None) -> int:
        def save(data: dict) -> None:
            atomic_write(path, json.dumps(data, ensure_ascii=False).encode())

        return await self.upsert_plan(client, text, save=save, path=path, markup=markup, html=True)

    async def ensure_topics(self, client: ForumClient, *, save: Callable[[dict], None]) -> None:
        async with self._lock:
            # Also persist the in-memory state when a previous save failed.
            if self.threads:
                save(self.snapshot())
            for topic, name in TOPIC_NAMES.items():
                if topic.value not in self.threads:
                    result = await client.create_forum_topic(chat_id=self.chat_id, name=name)
                    self.threads[topic.value] = result.message_thread_id
                    save(self.snapshot())

    async def upsert_plan(self, client: ForumClient, text: str, *, save: Callable[[dict], None],
                          path: Path | None = None, markup: InlineKeyboardMarkup | None = None,
                          html: bool = False) -> int:
        visible = telegram_visible_text(text) if html else text
        if not visible.strip() or len(visible.encode('utf-16-le')) // 2 > 4096:
            raise ValueError('План должен помещаться в одно сообщение Telegram.')
        buttons = markup.to_json() if markup else None
        options = {'parse_mode': 'HTML' if html else None}
        if html:
            options['reply_markup'] = markup
        async with self._lock:
            state = self if path is None else Workspace(self.chat_id, self.threads)
            if path is not None and path.is_file():
                data = json.loads(path.read_text(encoding='utf-8'))
                previous = {key: value for key, value in data['threads'].items() if key != Topic.TEAM.value}
                current = {key: value for key, value in self.threads.items() if key != Topic.TEAM.value}
                if data['chat_id'] == self.chat_id and previous == current:
                    state = Workspace(**{**data, 'threads': self.threads})
            if (path is not None and state.plan_message_id is not None and state.plan_pinned
                    and (state.plan_text, state.plan_buttons) == (text, buttons)):
                return state.plan_message_id
            if state.plan_message_id is not None and (state.plan_text, state.plan_buttons) != (text, buttons):
                try:
                    await client.edit_message_text(chat_id=self.chat_id, message_id=state.plan_message_id,
                                                   text=text, **options)
                except BadRequest as exc:
                    if 'message to edit not found' in str(exc).lower():
                        state.plan_message_id, state.plan_pinned = None, False
                    elif 'message is not modified' not in str(exc).lower():
                        raise
            if state.plan_message_id is None:
                result = await client.send_message(chat_id=self.chat_id, text=text,
                                                   message_thread_id=self.thread_id(Event.DAY_PLAN_UPDATED), **options)
                state.plan_message_id = result.message_id
            state.plan_text, state.plan_buttons = text, buttons
            save(state.snapshot())
            if not state.plan_pinned:
                pinned = await client.pin_chat_message(chat_id=self.chat_id, message_id=state.plan_message_id,
                                                       disable_notification=True)
                if not pinned:
                    raise RuntimeError('Telegram не подтвердил закрепление плана.')
                state.plan_pinned = True
                save(state.snapshot())
            return state.plan_message_id
