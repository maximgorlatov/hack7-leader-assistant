from __future__ import annotations

import argparse
import asyncio
import os
import hashlib
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import replace
from datetime import date, datetime, timedelta
from html import escape, unescape
from textwrap import wrap
from typing import TYPE_CHECKING

from telegram import Bot, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction as TelegramAction, ChatType, ParseMode
from telegram.error import RetryAfter, TelegramError
from telegram.request import HTTPXRequest
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes, Defaults, MessageHandler, filters,
)

from .authority import format_rub
from .autonomy import MailDecision
from .chat import ChatReply, answer_question
from .delivery import ADDRESS, MailTransport
from .followup import FollowupNotice
from .mail_groups import copies_label
from .models import Email, category_key, normalize
from .morning import (
    COMMITMENTS_TITLE, MorningPlan, compact_text, day_label, humanize_dates, render_plan_summary, render_telegram_html,
    telegram_html_pages, telegram_visible_text,
)
from .proactive import reply_draft, reply_key
from .profile import Profile
from .profile_store import Profiles
from .providers import ChatProvider, chat_providers
from .service import Draft, Service
from .settings import Settings
from .topics import Destination, Event, Workspace
from .triage import CUSTOMER, EXTERNAL, MANAGEMENT, MONEY, PEOPLE, REQUIRED_APPROVAL, Decision
from .voice import Deepgram

if TYPE_CHECKING:
    from .agent import AgentReply

LOG = logging.getLogger(__name__)
Context = ContextTypes.DEFAULT_TYPE
Transcribe = Callable[[bytes], Awaitable[str]]
Target = int | Destination


def _button(label: str, command: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(label, callback_data=command)


def _scope(service: Service) -> str:
    return hashlib.sha256(f'{service.profile.id}:{service.directory.resolve()}'.encode()).hexdigest()[:10]


def _message_parts(text: str, html: bool) -> tuple[str, ...]:
    visible = telegram_visible_text(text) if html else text
    if not visible.strip():
        return ()
    if len(visible.encode('utf-16-le')) <= 8192:
        return (text,)
    tokens = re.findall(r'</?(?:b|i|code|blockquote)>|&(?:amp|lt|gt|quot|#\d+|#x[0-9a-fA-F]+);|[\s\S]', text) if html else text
    parts, current, tags = [], [], []
    size = 0
    for token in tokens:
        if html and token.startswith('<') and len(token) > 1:
            if token.startswith('</'):
                tags.pop()
            else:
                tags.append(token[1:-1])
            current.append(token)
            continue
        units = len((unescape(token) if html else token).encode('utf-16-le')) // 2
        if size + units > 4096:
            parts.append(''.join([*current, *(f'</{tag}>' for tag in reversed(tags))]))
            current = [f'<{tag}>' for tag in tags]
            size = 0
        current.append(token)
        size += units
    parts.append(''.join(current))
    return tuple(parts)


async def _send(bot: Bot, chat: Target, text: str, **kwargs):
    if isinstance(chat, Destination):
        kwargs['message_thread_id'] = chat.thread_id
        chat = chat.chat_id
    markup = kwargs.pop('reply_markup', None)
    parts = _message_parts(text, kwargs.get('parse_mode') == ParseMode.HTML)
    result = None
    for index, part in enumerate(parts):
        options = dict(kwargs)
        if markup is not None and index == len(parts) - 1:
            options['reply_markup'] = markup
        result = await _send_part(bot, chat, part, **options)
    return result


async def _send_part(bot: Bot, chat: int, text: str, **kwargs):
    try:
        return await bot.send_message(chat, text, **kwargs)
    except RetryAfter as exc:
        wait = exc.retry_after
        seconds = wait.total_seconds() if isinstance(wait, timedelta) else wait
        await asyncio.sleep(seconds + .1)
        return await bot.send_message(chat, text, **kwargs)


async def _text(bot: Bot, chat: Target, text: str, *, markup=None) -> None:
    chunks = []
    while text:
        boundary = len(text)
        if boundary > 1900:
            split = text.rfind('\n', 1, 1900)
            boundary = split + 1 if split >= 0 else 1900
        chunks.append(escape(text[:boundary], quote=False))
        text = text[boundary:]
    for index, part in enumerate(chunks):
        await _send(bot, chat, part, parse_mode=ParseMode.HTML,
                    reply_markup=markup if index == len(chunks) - 1 else None)


async def _typing(bot: Bot, chat: Target) -> None:
    options = {}
    if isinstance(chat, Destination):
        options['message_thread_id'] = chat.thread_id
        chat = chat.chat_id
    while True:
        with suppress(TelegramError):
            await bot.send_chat_action(chat, TelegramAction.TYPING, **options)
        await asyncio.sleep(4)


def _decision_display(mail: Email, decision: Decision) -> tuple[str, str]:
    category = category_key(mail.category)
    reason = next((reason for reason in (MONEY, PEOPLE, CUSTOMER, MANAGEMENT, EXTERNAL)
                   if decision.reason.startswith(reason)), REQUIRED_APPROVAL.get(category))
    subject = normalize(mail.subject)
    if reason == MONEY:
        action = ('согласовать перенос бюджета' if 'перераспределение бюджета' in subject
                  else 'согласовать сумму или условия')
        return '💰', action
    if reason == PEOPLE:
        return '👤', 'согласовать отпуск' if 'отпуск' in subject else 'принять кадровое решение'
    if reason == MANAGEMENT:
        return '✉️', 'согласовать ответ руководству'
    if reason == CUSTOMER:
        return '🤝', 'подтвердить условия для клиента'
    if category in {'приглашение', 'внешнее', 'выступление', 'внешнее_выступление'} or (
        'внешнее выступление' in normalize(decision.reason)
    ):
        return '🎤', 'решить, принять ли приглашение'
    if reason == EXTERNAL:
        return '🤝', 'подтвердить внешнее обязательство'
    if category == 'клиент' or normalize(mail.sender_role) == 'клиент':
        return '🤝', 'решить, как ответить клиенту'
    if decision.source in {'correction', 'leader_note'} and not decision.reason.startswith('Для писем от '):
        return '✋', decision.reason
    return '✋', 'решить, как ответить на письмо'


def _decision_card(mail: Email, decision: Decision, count: int, draft: str) -> str:
    icon, action = _decision_display(mail, decision)
    # Saved rules include a machine-generated sender and subject before the leader's note.
    if 'Для писем от ' in decision.reason:
        note = decision.reason.partition('» — спросить руководителя. ')[2]
        action = note or action
    subject = escape(compact_text(mail.subject, 180), quote=False) or 'Без темы'
    sender = escape(compact_text(mail.from_name, 100), quote=False) or 'Отправитель не указан'
    copies = copies_label(count).strip(' ()')
    lines = [f'{icon} <b>{subject}</b>', sender + (f' · <i>×{copies}</i>' if copies else '')]
    body = compact_text(mail.body, 400)
    if body:
        lines.extend(('', f'<blockquote>{escape(body, quote=False)}</blockquote>'))
    lines.extend(('', f'<b>Что нужно:</b> {escape(compact_text(action, 180), quote=False)}'))
    lines.extend(('', '<b>✉️ Предлагаемый ответ</b>', escape(draft, quote=False)))
    return '\n'.join(lines)


def _reply_button(key: str, scope: str) -> InlineKeyboardButton:
    return _button('📨 Отправить этот ответ', f's:reply:{key}:{scope}')


async def _send_chat_offers(bot: Bot, chat: Target, service: Service, reply: ChatReply | AgentReply,
                            workspace: Workspace | None = None) -> None:
    scope = _scope(service)
    if reply.commitments:
        lines = [f'<b>{COMMITMENTS_TITLE}</b>']
        lines.extend(f'• {escape(compact_text(item, 600), quote=False)}' for item in reply.commitments)
        for page in telegram_html_pages(lines):
            await _send(bot, chat, page, parse_mode=ParseMode.HTML)
    for key, subject, draft in reply.mail_offers:
        title = escape(compact_text(subject, 180), quote=False)
        text = f'✉️ <b>{title}</b>\n\n<b>Предлагаемый ответ</b>\n{escape(draft, quote=False)}'
        keyboard = InlineKeyboardMarkup([[_reply_button(key, scope)]])
        target = workspace.destination(Event.MAIL_APPROVAL) if workspace else chat
        await _send(bot, target, text, parse_mode=ParseMode.HTML, reply_markup=keyboard)
    for key, preview in reply.reminders:
        when, _, content = preview.partition(' · ')
        meeting, _, task = content.partition('\n')
        text = (f'🔔 <code>{escape(when, quote=False)}</code> — <b>{escape(compact_text(meeting, 180), quote=False)}</b>'
                f'\n{escape(compact_text(task, 600), quote=False)}')
        keyboard = InlineKeyboardMarkup([[_button('🔔 Напомнить', f'r:remind:{key}:{scope}')]])
        target = workspace.destination(Event.MEETING_REMINDER) if workspace else chat
        await _send(bot, target, text, parse_mode=ParseMode.HTML, reply_markup=keyboard)


async def send_plan(bot: Bot, chat: Target, service: Service, *, expanded_day: date | None = None,
                    workspace: Workspace | None = None, cards: bool = True, interactive: bool = True,
                    prepared: tuple[MorningPlan, dict[str, int]] | None = None) -> None:
    plan, ids = prepared if prepared is not None else await asyncio.to_thread(service.plan, expanded_day)
    parts = render_telegram_html(plan)
    scope = _scope(service)
    if workspace is not None:
        chat = workspace.destination(Event.DAY_PLAN_UPDATED)
        if expanded_day is None:
            if len(parts) > 1:
                buttons = InlineKeyboardMarkup(
                    [[_button('Показать всё', f'd:expand:{plan.today.isoformat()}:{scope}')]],
                )
                text = render_plan_summary(plan)
            else:
                buttons = _plan_reminders(plan, scope)
                text = parts[0]
            path = workspace.plan_path or service.directory / 'telegram-plan.json'
            await workspace.publish_plan(bot, path, text, markup=buttons)
            return
    elif expanded_day is None:
        rows = sum(max(1, len(wrap(line, width=40))) for line in telegram_visible_text(parts[0]).splitlines())
        if len(parts) > 1 or rows > 16:
            buttons = InlineKeyboardMarkup([[_button('Показать всё', f'd:expand:{plan.today.isoformat()}:{scope}')]])
            await _send(bot, chat, render_plan_summary(plan), parse_mode=ParseMode.HTML, reply_markup=buttons)
            return
    reminders = _plan_reminders(plan, scope) if interactive else None
    for index, part in enumerate(parts):
        markup = reminders if index == len(parts) - 1 else None
        await _send(bot, chat, part, parse_mode=ParseMode.HTML, reply_markup=markup)
    if workspace is not None or not cards:
        return
    for mail, decision in plan.approvals:
        proposal = await asyncio.to_thread(service.mail_proposal, ids[mail.id])
        await send_mail_card(bot, chat, service, mail, decision, ids[mail.id],
                             plan.approval_counts.get(mail.id, 1), proposal)


def _plan_reminders(plan, scope: str):
    rows = [
        [_button(f'🔔 Напомнить · {compact_text(item.task_title, 40)}', f'r:remind:{item.key}:{scope}')]
        for item in plan.meeting_reminders
    ]
    return InlineKeyboardMarkup(rows) if rows else None


async def send_mail_card(bot: Bot, chat: Target, service: Service, mail: Email,
                         decision: Decision, item: int, count: int, proposal: MailDecision | None, *,
                         status: str = '', review_required: bool | None = None) -> None:
    key = f'{item}:{_scope(service)}'
    buttons = [
        [_button('✅ Утвердить', f'm:approve:{key}'), _button('❌ Отклонить', f'm:reject:{key}')],
        [_button('👉 Поручить', f'm:delegate:{key}'), _button('✏️ Поправить', f'm:edit:{key}')],
    ]
    draft = service.mail_proposal_preview(mail, proposal) if proposal else reply_draft(mail, decision)
    if not proposal and ADDRESS.fullmatch(mail.from_email):
        buttons.insert(0, [_reply_button(reply_key(mail, draft), _scope(service))])
    card = _decision_card(mail, decision, count, draft)
    if proposal and proposal.key.kind == 'delegate':
        person = service.organization().resolve(proposal.key.assignee)
        name = escape(person.name if person else proposal.key.assignee, quote=False)
        card = card.replace('✉️ Предлагаемый ответ', f'👉 Поручение · {name}')
    if status:
        card = f'{card}\n\n<b>{escape(status, quote=False)}</b>'
    elif proposal:
        if review_required is None:
            review_required = await asyncio.to_thread(service.mail_needs_review, proposal)
        if review_required:
            card = f'✋ <b>Контрольный вопрос после правки</b>\nПодтвердите обновлённый текст.\n\n{card}'
    await _send(bot, chat, card, parse_mode=ParseMode.HTML,
                reply_markup=None if status else InlineKeyboardMarkup(buttons))


async def send_mail_summary(bot: Bot, chat: Target, mail: Email, decision: Decision, count: int) -> None:
    await _text(bot, chat, f'{mail.subject}{copies_label(count)}\n{mail.from_name}\n'
                           f'{mail.body}\n\n{decision.action.value.replace("_", " ").capitalize()} · {decision.reason}')


_PROTOCOL_HEADING = re.compile(r'^#{1,6}\s+(.+)$')
_PROTOCOL_BULLET = re.compile(r'^(?:[-*+]\s+)?(?:\[([ xX✓])\]\s*)(.*)$|^[-*+]\s+(.+)$')
_PROTOCOL_INLINE = re.compile(r'\*\*([^*]+)\*\*|(?<!\w)\*([^*]+)\*(?!\w)|`([^`]+)`')


def _protocol_lines(body: str) -> list[str]:
    def inline(value: str) -> str:
        result = []
        start = 0
        for match in _PROTOCOL_INLINE.finditer(value):
            tag = ('b', 'i', 'code')[match.lastindex - 1]
            result.extend((escape(value[start:match.start()], quote=False),
                           f'<{tag}>{escape(match[match.lastindex], quote=False)}</{tag}>'))
            start = match.end()
        result.append(escape(value[start:], quote=False))
        return ''.join(result)

    lines = []
    for line in humanize_dates(body).splitlines():
        line = line.strip()
        if heading := _PROTOCOL_HEADING.match(line):
            lines.extend(f'<b>{escape(part, quote=False)}</b>' for part in wrap(heading[1], width=1000))
        else:
            if bullet := _PROTOCOL_BULLET.match(line):
                icon = '✅' if bullet[1] and bullet[1] != ' ' else '•'
                line = f'{icon} {bullet[3] or bullet[2]}'
            lines.extend(inline(part) for part in (wrap(line, width=1000) or ['']))
    return lines


async def send_draft(bot: Bot, chat: Target, service: Service, draft: Draft, *, recipients: str = '') -> None:
    key = f'{draft.id}:{draft.revision}:{_scope(service)}'
    title = '📝 <b>Протокол на утверждение</b>'
    row = [_button('✅ Утвердить', f'p:approve:{key}'), _button('✏️ Поправить', f'p:edit:{key}')]
    if draft.status == 'approved':
        title = '✅ <b>Протокол утверждён</b>'
        if recipients:
            title += f'\nРассылка в демо-Outlook · {escape(recipients, quote=False)}'
        row = []
    if draft.status == 'approving':
        title = '📝 <b>Протокол утверждён</b>\n<i>Нужно повторить отправку.</i>'
        row = [_button('🔁 Повторить отправку', f'p:approve:{key}')]
    pages = telegram_html_pages([*title.splitlines(), '', *_protocol_lines(draft.body)])
    for index, part in enumerate(pages):
        await _send(bot, chat, part, parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([row]) if row and index == len(pages) - 1 else None)


async def send_welcome(bot: Bot, chat: Target, *, examples: tuple[str, ...] = ()) -> None:
    text = ('👋 <b>Ваш помощник</b>\n'
            'Задайте вопрос текстом, голосом или через /ask.\n\n'
            '☀️ /plan — план на сегодня\n'
            '📝 /protocol — протоколы на утверждение\n'
            '📊 /metrics — итоги недели\n'
            '👤 /profile — ваш профиль\n'
            '/reset — начать диалог заново')
    if examples:
        text += '\n\n' + '\n'.join(f'• {escape(question, quote=False)}' for question in examples)
    await _send(bot, chat, text, parse_mode=ParseMode.HTML)


def metrics_text(metrics: dict, *, telegram: bool = False) -> str:
    mail = '—' if metrics['mail_percent'] is None else f'{metrics["mail_percent"]:g}%'
    seconds = '—' if metrics['protocol_seconds'] is None else f'{metrics["protocol_seconds"]:g} с'
    tasks = metrics['tasks']
    first = f'{tasks["closed_first"]}/{tasks["closed"]}' if tasks['closed'] else '—'
    title = f'Неделя с {day_label(metrics["week_start"], full=True)}'
    if telegram:
        title = f'📊 <b>{title}</b>'
    return (f'{title}\n\n'
            f'⏱ Экономия времени (оценка) · {metrics["hours"]:g} ч\n'
            f'✉️ Письма без вашего участия · {mail} ({metrics["mail_autonomous"]}/{metrics["mail_total"]})\n'
            f'📝 От встречи до черновика · {seconds}\n'
            f'✅ Закрыто с первой встречи · {first}\n'
            f'✏️ Запомнено правок · {metrics["corrections"]}')


def _profile_pages(profile: Profile) -> tuple[str, ...]:
    budget = format_rub(profile.expense_limit_rub * 100)
    timezone = escape(str(profile.timezone), quote=False)
    expenses = (f'Разовый расход без согласования · до {budget}'
                if profile.expense_limit_rub else 'Расходы требуют согласования')
    lines = [
        '👤 <b>Ваш профиль</b>',
        f'<b>{escape(compact_text(profile.name, 180), quote=False)}</b>',
        '',
        f'☀️ Утренний план в <code>{profile.morning_at:%H:%M}</code> · {timezone}',
        f'💰 {expenses}',
    ]
    lines.extend(('', '<b>✍️ Стиль</b>'))
    lines.extend(escape(part, quote=False) for part in wrap(humanize_dates(profile.style), width=1000))
    if profile.goals:
        lines.extend(('', '<b>🎯 Цели</b>'))
        for goal in profile.goals:
            lines.extend(escape(part, quote=False) for part in wrap(f'• {humanize_dates(goal)}', width=1000))
    return telegram_html_pages(lines)


class TelegramUI:
    def __init__(self, settings: Settings, transcribe: Transcribe,
                 providers: tuple[ChatProvider, ...] | None = None, *, workspace: Workspace | None = None) -> None:
        self.settings = settings
        self.transcribe = transcribe
        self.providers = chat_providers(settings.env()) if providers is None else providers
        self.workspace = workspace
        owner_profile = settings.chats().get(settings.topic_owner) if workspace else None
        self.topic_users = {settings.topic_owner}
        if owner_profile:
            self.topic_users.update(Profiles(settings.active()).get(owner_profile).telegram_users)

    def location(self, update: Update) -> tuple[Target, str] | None:
        chat = update.effective_chat
        if chat is None:
            return None
        chats = self.settings.chats()
        if chat.type == ChatType.PRIVATE:
            return (chat.id, chats[chat.id]) if chat.id in chats else None
        if self.workspace is None or chat.id != self.workspace.chat_id or chat.type != ChatType.SUPERGROUP:
            return None
        user = update.effective_user
        message = update.effective_message
        thread = getattr(message, 'message_thread_id', None)
        profile = chats.get(self.settings.topic_owner)
        if not user or user.is_bot or thread not in self.workspace.threads.values() or not profile:
            return None
        if user.id not in self.topic_users:
            return None
        return Destination(chat.id, thread), profile

    def target(self, update: Update, event: Event | None = None) -> Target:
        chat = update.effective_chat
        if self.workspace and chat.id == self.workspace.chat_id:
            if event is not None:
                return self.workspace.destination(event)
            return Destination(chat.id, update.effective_message.message_thread_id)
        return chat.id

    def state_key(self, update: Update, key: str, *, target: Target | None = None):
        target = self.target(update) if target is None else target
        return (key, target.thread_id, update.effective_user.id) if isinstance(target, Destination) else key

    def group_workspace(self, update: Update) -> Workspace | None:
        return self.workspace if isinstance(self.target(update), Destination) else None

    async def service(self, update: Update) -> Service | None:
        location = self.location(update)
        if location is None:
            return None
        _, profile = location
        return await asyncio.to_thread(Service, self.settings, profile)

    async def command(self, update: Update, context: Context) -> None:
        service = await self.service(update)
        if service is None or update.effective_message is None:
            return
        chat = self.target(update)
        workspace = self.group_workspace(update)
        name, *arguments = update.effective_message.text.split(maxsplit=1)
        command = name.split('@')[0].lower()
        if command == '/start':
            await send_welcome(context.bot, chat)
            await send_plan(context.bot, chat, service, workspace=workspace)
        elif command == '/plan':
            await send_plan(context.bot, chat, service, workspace=workspace)
        elif command == '/ask':
            if arguments:
                await self._ask(context.bot, chat, service, arguments[0])
            else:
                await _text(context.bot, chat, 'Напишите вопрос после /ask. Например, /ask что у меня срочного сегодня?')
        elif command == '/reset':
            await asyncio.to_thread(service.reset_chat)
            await _text(context.bot, chat, 'История диалога и неподтверждённые предложения очищены.')
        elif command == '/metrics':
            metrics = await asyncio.to_thread(service.metrics)
            await _send(context.bot, chat, metrics_text(metrics, telegram=True), parse_mode=ParseMode.HTML)
        elif command == '/protocol':
            chat = self.target(update, Event.PROTOCOL_APPROVAL)
            drafts = await asyncio.to_thread(service.drafts)
            if not drafts:
                await _send(context.bot, chat, '📝 <b>Протоколы</b>\nНа утверждение пока ничего нет.',
                            parse_mode=ParseMode.HTML)
            for draft in drafts:
                await send_draft(context.bot, chat, service, draft)
                if workspace is not None or not self.workspace or service.profile.id != self.settings.chats().get(
                    self.settings.topic_owner
                ):
                    await asyncio.to_thread(service.mark_announced, draft.id)
        elif command == '/profile':
            for page in _profile_pages(service.profile):
                await _send(context.bot, chat, page, parse_mode=ParseMode.HTML)

    async def _prompt(self, update: Update, bot: Bot, chat: Target, context: Context, intent: tuple, prompt: str) -> None:
        message = await _send(bot, chat, escape(prompt), parse_mode=ParseMode.HTML,
                              reply_markup=ForceReply(selective=False))
        context.chat_data[self.state_key(update, 'edit', target=chat)] = (*intent, message.message_id)

    async def _ask(self, bot: Bot, chat: Target, service: Service, question: str) -> None:
        question = question.strip()
        if not question or len(question) > 6000:
            await _text(bot, chat, 'Отправьте вопрос длиной до 6000 символов.')
            return
        typing = asyncio.create_task(_typing(bot, chat))
        try:
            reply = await asyncio.to_thread(answer_question, service, question, self.providers)
        finally:
            typing.cancel()
            with suppress(asyncio.CancelledError):
                await typing
        await _send(bot, chat, reply.text, parse_mode=ParseMode.HTML)
        if reply.proposal is not None:
            item, preview = reply.proposal
            keyboard = InlineKeyboardMarkup([[_button('Подтвердить', f'a:confirm:{item}:{_scope(service)}')]])
            await _text(bot, chat, preview, markup=keyboard)
        await _send_chat_offers(bot, chat, service, reply, self.workspace if isinstance(chat, Destination) else None)

    async def callback(self, update: Update, context: Context) -> None:
        query = update.callback_query
        service = await self.service(update)
        if service is None:
            return
        await query.answer()
        chat = self.target(update)
        kind, operation, key, *version, scope = query.data.split(':')
        if scope != _scope(service):
            await _text(context.bot, chat, 'Кнопка относится к другому профилю или прогону.')
            return
        try:
            if kind in ('s', 'r'):
                handler = service.confirm_mail_offer if kind == 's' else service.confirm_meeting_reminder
                result = await asyncio.to_thread(handler, key)
                chat = self.target(update, Event.MAIL_APPROVAL if kind == 's' else Event.MEETING_REMINDER)
                await _text(context.bot, chat, result)
                return
            if kind in ('t', 'f'):
                handler, item = ((service.close_assignment, key) if kind == 't' else
                                 (service.close_followup_notice, int(key)))
                result = await asyncio.to_thread(handler, item)
                with suppress(TelegramError):
                    await query.edit_message_reply_markup(reply_markup=None)
                await _text(context.bot, chat, result)
                return
            if kind == 'q':
                result = await asyncio.to_thread(service.acknowledge_meeting_question, key)
                with suppress(TelegramError):
                    await query.edit_message_reply_markup(reply_markup=None)
                await _text(context.bot, chat, result)
                return
            if kind == 'x':
                result = await asyncio.to_thread(service.review_autopilot, key)
                with suppress(TelegramError):
                    await query.edit_message_reply_markup(reply_markup=None)
                await _text(context.bot, chat, result)
                return
            if kind == 'o':
                if operation == 'move':
                    await self._prompt(update, context.bot, chat, context,
                                       ('overdue', key, update.effective_message.message_id, scope),
                                       'Введите новый срок в формате ГГГГ-ММ-ДД.')
                else:
                    result = await asyncio.to_thread(service.act_on_overdue, key, operation)
                    if operation == 'take':
                        with suppress(TelegramError):
                            await query.edit_message_reply_markup(reply_markup=None)
                    await _text(context.bot, chat, result)
                return
            if kind == 'd':
                workspace = self.group_workspace(update)
                await send_plan(context.bot, chat, service, expanded_day=date.fromisoformat(key), workspace=workspace)
                if workspace is None:
                    await query.edit_message_reply_markup(reply_markup=None)
                return
            item = int(key)
            if kind == 'a':
                result = await asyncio.to_thread(service.confirm_chat_action, item)
                await query.edit_message_reply_markup(reply_markup=None)
                await _text(context.bot, chat, result)
            elif kind == 'm' and operation == 'edit':
                proposal = await asyncio.to_thread(service.mail_proposal, item)
                prompt = ('Введите исправленный текст поручения или ответа.' if proposal else
                          'Напишите правило: «в сводку», «всегда ко мне», «игнорировать», '
                          '«авто» или «делегировать sales». Комментарий можно добавить после |.')
                await self._prompt(update, context.bot, chat, context, ('mail', item, 0, scope), prompt)
            elif kind == 'm' and operation == 'delegate':
                routes = ', '.join(service.profile.routes)
                await self._prompt(update, context.bot, chat, context, ('delegate', item, 0, scope),
                                   'Кому поручить? Напишите полное имя сотрудника.'
                                   + (f' Можно указать маршрут из профиля: {routes}.' if routes else ''))
            elif kind == 'm':
                result = await asyncio.to_thread(service.resolve_mail, item, operation)
                await query.edit_message_reply_markup(reply_markup=None)
                await _text(context.bot, chat, result)
            elif operation == 'edit':
                await self._prompt(update, context.bot, chat, context, ('protocol', item, int(version[0]), scope),
                                   'Отправьте исправленный протокол или замену «было => стало». '
                                   'Голосом скажите «Было … Стало …».')
            else:
                result = await asyncio.to_thread(service.approve_protocol, item, int(version[0]))
                await query.edit_message_reply_markup(reply_markup=None)
                await _text(context.bot, chat, result)
        except ValueError as exc:
            await _text(context.bot, chat, str(exc))

    async def edit(self, update: Update, context: Context) -> None:
        service = await self.service(update)
        message = update.effective_message
        if service is None or message is None:
            return
        edit_key = self.state_key(update, 'edit')
        intent = context.chat_data.get(edit_key)
        if intent and intent[3] != _scope(service):
            context.chat_data.pop(edit_key, None)
            intent = None
        if intent and message.reply_to_message and message.reply_to_message.message_id != intent[4]:
            return
        chat = self.target(update)
        try:
            if message.voice:
                if (message.voice.file_size or 0) > 20_000_000:
                    raise ValueError('Голосовое сообщение слишком большое. Отправьте короткую запись.')
                audio = await message.voice.get_file()
                text = await self.transcribe(bytes(await audio.download_as_bytearray()))
            else:
                text = message.text.strip()
            if intent is None:
                await self._ask(context.bot, chat, service, text)
                return
            kind, item, version, _, _ = intent
            if kind == 'protocol':
                draft, rule = await asyncio.to_thread(service.edit_protocol, item, version, text)
                await _text(context.bot, chat, f'Запомнил правило для следующих протоколов.\n{rule}')
                await send_draft(context.bot, chat, service, draft)
            elif kind == 'mail':
                if await asyncio.to_thread(service.mail_proposal, item):
                    result = await asyncio.to_thread(service.resolve_mail, item, 'edit', text)
                    await _text(context.bot, chat, result)
                else:
                    rule = await asyncio.to_thread(service.correct_mail, item, text)
                    await _text(context.bot, chat, f'Запомнил правило.\n{rule}')
            elif kind == 'overdue':
                result = await asyncio.to_thread(service.act_on_overdue, item, 'move', text)
                with suppress(TelegramError):
                    await context.bot.edit_message_reply_markup(
                        chat_id=update.effective_chat.id, message_id=version, reply_markup=None)
                await _text(context.bot, chat, result)
            else:
                result = await asyncio.to_thread(service.resolve_mail, item, 'delegate', text)
                await _text(context.bot, chat, result)
            context.chat_data.pop(edit_key, None)
        except ValueError as exc:
            await _text(context.bot, chat, str(exc))


async def send_autonomy_report(bot: Bot, chat: Target, service: Service, decision_id: str, report: str, *,
                               closed: bool = False) -> None:
    button = _button('Вернуть на проверку', f'x:review:{decision_id}:{_scope(service)}')
    await _text(bot, chat, f'Автопилот\n{report}', markup=None if closed else InlineKeyboardMarkup([[button]]))


async def send_pending_mail(bot: Bot, chat: Target, service: Service) -> None:
    for decision_id, report in await asyncio.to_thread(service.pending_autonomy_reports):
        await send_autonomy_report(bot, chat, service, decision_id, report)
        await asyncio.to_thread(service.acknowledge_autonomy_report, decision_id)
    for item, mail, decision, count, proposal in await asyncio.to_thread(service.telegram_mail_actions):
        await send_mail_card(bot, chat, service, mail, decision, item, count, proposal)
        await asyncio.to_thread(service.mark_telegram_sent, f'mail:{item}')


async def send_assignment_notice(bot: Bot, chat: Target, service: Service, text: str, kind: str, task: str, *,
                                 closed: bool = False, recipient: str = '', overdue_controls: bool = False) -> None:
    key = f'{task}:{_scope(service)}'
    markup = None
    if not closed and overdue_controls:
        markup = InlineKeyboardMarkup([[
            _button('Напомнить', f'o:remind:{key}'), _button('Перенести', f'o:move:{key}'),
            _button('Забрать себе', f'o:take:{key}'),
        ]])
    elif not closed and kind != 'assign_owner':
        markup = InlineKeyboardMarkup([[_button('Закрыть поручение', f't:close:{key}')]])
    if recipient:
        text = f'Кому · {recipient}\n{text}'
    await _text(bot, chat, humanize_dates(text), markup=markup)


async def send_followup_notice(bot: Bot, chat: Target, service: Service, notice: FollowupNotice, *,
                               closed: bool = False, recipient: str = '') -> None:
    markup = None
    if not closed and notice.kind in ('reminder', 'escalation'):
        key = f'{notice.id}:{_scope(service)}'
        markup = InlineKeyboardMarkup([[_button('Остановить контроль ответа', f'f:close:{key}')]])
    text = f'Кому · {recipient}\n{notice.text}' if recipient else notice.text
    if notice.kind == 'escalation':
        text = f'⚠️ Эскалация\n{text}'
    await _text(bot, chat, text, markup=markup)


async def send_task_notices(bot: Bot, chat: Target, service: Service) -> None:
    for key, text, kind, task in await asyncio.to_thread(service.telegram_assignment_notices):
        await send_assignment_notice(bot, chat, service, text, kind, task)
        await asyncio.to_thread(service.mark_telegram_sent, key)
    for notice in await asyncio.to_thread(service.tick_followup):
        await send_followup_notice(bot, chat, service, notice)
        await asyncio.to_thread(service.acknowledge_followup, notice.id)


async def tick_chat(bot: Bot, settings: Settings, chat: int, profile: str,
                    now: datetime | None = None, *, workspace: Workspace | None = None,
                    transport: MailTransport | None = None) -> None:
    service = await asyncio.to_thread(Service, settings, profile, **({'clock': lambda: now} if now else {}))
    def destination(event: Event) -> Target:
        return workspace.destination(event) if workspace else chat

    instant = now or service.clock()
    local = instant.astimezone(service.profile.timezone)
    sent_plan = False
    if (workspace or not settings.demo or now is not None) and local.time() >= service.profile.morning_at:
        if not await asyncio.to_thread(service.morning_sent, local.date()):
            await asyncio.to_thread(service.remind, local.date())
            await send_plan(bot, chat, service, workspace=workspace, cards=not settings.managed_mail)
            await asyncio.to_thread(service.morning_sent, local.date(), mark=True)
            sent_plan = True
    if not settings.demo or now is not None:
        await asyncio.to_thread(service.ingest)
    if settings.meeting_output:
        await asyncio.to_thread(service.import_meeting_outbox, settings.meeting_output)
    if workspace and not sent_plan and (settings.demo or local.time() >= service.profile.morning_at):
        await send_plan(bot, chat, service, workspace=workspace)
    if settings.managed_mail or workspace:
        await send_pending_mail(bot, destination(Event.MAIL_APPROVAL), service)
        await send_task_notices(bot, destination(Event.ASSIGNMENT_PENDING), service)
        for key, text in await asyncio.to_thread(service.meeting_updates):
            markup = InlineKeyboardMarkup([[_button('Рассмотрено', f'q:ack:{key}:{_scope(service)}')]])
            await _text(bot, destination(Event.MEETING_WRAPUP), text, markup=markup)
            await asyncio.to_thread(service.mark_telegram_sent, key)
    for draft in await asyncio.to_thread(service.drafts, unannounced=True):
        await send_draft(bot, destination(Event.PROTOCOL_APPROVAL), service, draft)
        await asyncio.to_thread(service.mark_announced, draft.id)
    if transport is not None:
        await asyncio.to_thread(service.flush_mail, transport)


async def _schedule(application: Application, settings: Settings, workspace: Workspace | None,
                    transport: MailTransport | None) -> None:
    while True:
        try:
            jobs = await asyncio.gather(*(
                tick_chat(application.bot, settings, chat, profile,
                          workspace=workspace if chat == settings.topic_owner else None, transport=transport)
                for chat, profile in settings.chats().items()
            ), return_exceptions=True)
            for result in jobs:
                if isinstance(result, Exception):
                    LOG.warning('Ошибка планировщика: %s', type(result).__name__)
        except ValueError as exc:
            LOG.warning('%s', exc)
        await asyncio.sleep(15)


def build_application(settings: Settings, transcribe: Transcribe | None = None) -> Application:
    from .agent import register_handlers

    settings = replace(settings, managed_mail=True)
    config = settings.env()
    token = settings.dotenv().get('TELEGRAM_BOT_TOKEN')
    if not token or not settings.chats():
        raise ValueError('Заполните TELEGRAM_BOT_TOKEN и TELEGRAM_CHATS в .env.')
    workspace = Workspace.load(settings.topics) if settings.topics and settings.topics.is_file() else None
    if workspace and settings.topic_owner not in settings.chats():
        raise ValueError('В TELEGRAM_CHATS нет владельца группы с темами.')
    ui = TelegramUI(settings, transcribe or Deepgram(config.get('DEEPGRAM_API_KEY') or '', fallback=config.get('DEEPGRAM_API_KEY_2') or ''), workspace=workspace)
    transport = MailTransport.from_config(config)

    async def start(application: Application) -> None:
        application.bot_data['scheduler'] = asyncio.create_task(_schedule(application, settings, workspace, transport))

    async def stop(application: Application) -> None:
        task = application.bot_data.pop('scheduler', None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def report_error(update: object, context: Context) -> None:
        LOG.error('Ошибка Telegram: %s', type(context.error).__name__)
        if isinstance(update, Update) and (location := ui.location(update)) is not None:
            with suppress(TelegramError, OSError):
                await _text(context.bot, location[0], 'Действие прервалось. Повторите попытку.')

    builder = Application.builder().token(token)
    if os.environ.get('ASSISTANT_LONG_TIMEOUTS') == '1':
        builder = (builder.request(HTTPXRequest(connect_timeout=20, read_timeout=40, write_timeout=40, pool_timeout=30))
                   .get_updates_request(HTTPXRequest(connect_timeout=20, read_timeout=60, write_timeout=40, pool_timeout=30)))
    app = (builder.defaults(Defaults(parse_mode=ParseMode.HTML))
           .post_init(start).post_stop(stop).post_shutdown(stop).build())
    app.add_handler(CommandHandler(['start', 'plan', 'metrics', 'protocol', 'profile', 'ask', 'reset'], ui.command))
    app.add_handler(CallbackQueryHandler(
        ui.callback, pattern=r'^(?:m:(?:approve|reject|delegate|edit):\d+|p:(?:approve|edit):\d+:\d+'
                             r'|a:confirm:\d+|(?:s:reply|r:remind):[0-9a-f]{24}'
                             r'|d:expand:\d{4}-\d{2}-\d{2}|t:close:a-[0-9a-f]{16}|f:close:\d+'
                             r'|o:(?:remind|move|take):a-[0-9a-f]{16}'
                             r'|(?:q:ack|x:review):[0-9a-f]{24}):[0-9a-f]{10}$'))
    app.add_handler(MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.VOICE, ui.edit))
    app.add_error_handler(report_error)
    register_handlers(app, ui)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description='Telegram-бот руководителя')
    parser.add_argument('--demo', action='store_true', help='Использовать отдельное состояние демо')
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    try:
        app = build_application(Settings.load(demo=args.demo))
    except ValueError as exc:
        parser.error(str(exc))
    app.run_polling(allowed_updates=['message', 'callback_query'])


if __name__ == '__main__':
    main()
