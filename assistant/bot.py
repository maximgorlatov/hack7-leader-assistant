from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime, timedelta
from html import escape

from telegram import Bot, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction as TelegramAction, ChatType, ParseMode
from telegram.error import RetryAfter, TelegramError
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes, Defaults, MessageHandler, filters,
)

from .chat import answer_question
from .delivery import ADDRESS
from .mail_groups import copies_label
from .morning import render_telegram_html
from .proactive import reply_draft, reply_key
from .providers import ChatProvider, chat_providers
from .service import Draft, Service
from .settings import Settings
from .voice import Deepgram

LOG = logging.getLogger(__name__)
Context = ContextTypes.DEFAULT_TYPE
Transcribe = Callable[[bytes], Awaitable[str]]


def _button(label: str, command: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(label, callback_data=command)


def _scope(service: Service) -> str:
    return hashlib.sha256(f'{service.profile.id}:{service.directory.resolve()}'.encode()).hexdigest()[:10]


async def _send(bot: Bot, chat: int, text: str, **kwargs):
    try:
        return await bot.send_message(chat, text, **kwargs)
    except RetryAfter as exc:
        wait = exc.retry_after
        seconds = wait.total_seconds() if isinstance(wait, timedelta) else wait
        await asyncio.sleep(seconds + .1)
        return await bot.send_message(chat, text, **kwargs)


async def _text(bot: Bot, chat: int, text: str, *, markup=None) -> None:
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


async def _typing(bot: Bot, chat: int) -> None:
    while True:
        with suppress(TelegramError):
            await bot.send_chat_action(chat, TelegramAction.TYPING)
        await asyncio.sleep(4)


async def send_plan(bot: Bot, chat: int, service: Service) -> None:
    plan, ids = await asyncio.to_thread(service.plan)
    parts = render_telegram_html(plan)
    reminder_buttons = [
        [_button(f'Напомнить · {item.task_title[:40]}', f'r:remind:{item.key}:{_scope(service)}')]
        for item in plan.meeting_reminders
    ]
    for index, part in enumerate(parts):
        if index == len(parts) - 1 and reminder_buttons:
            await _send(bot, chat, part, reply_markup=InlineKeyboardMarkup(reminder_buttons))
        else:
            await _send(bot, chat, part)
    for mail, decision in plan.approvals:
        key = f'{ids[mail.id]}:{_scope(service)}'
        buttons = [
            [_button('Утвердить', f'm:approve:{key}'), _button('Отклонить', f'm:reject:{key}')],
            [_button('Делегировать…', f'm:delegate:{key}'), _button('Поправить', f'm:edit:{key}')],
        ]
        draft = reply_draft(mail, decision)
        if ADDRESS.fullmatch(mail.from_email):
            buttons.insert(0, [_button('Отправить этот ответ', f's:reply:{reply_key(mail, draft)}:{_scope(service)}')])
        copies = copies_label(plan.approval_counts.get(mail.id, 1))
        await _text(bot, chat, f'{mail.id} · {mail.subject}{copies}\n{mail.from_name} · {mail.from_email}\n'
                    f'{decision.reason}\n\n{mail.body}\n\nПредлагаемый ответ\n{draft}',
                    markup=InlineKeyboardMarkup(buttons))


async def send_draft(bot: Bot, chat: int, service: Service, draft: Draft) -> None:
    key = f'{draft.id}:{draft.revision}:{_scope(service)}'
    buttons = InlineKeyboardMarkup([
        [_button('Утвердить', f'p:approve:{key}'), _button('Править', f'p:edit:{key}')],
    ])
    title = f'Протокол #{draft.id} · версия {draft.revision}'
    if draft.status == 'approving':
        title += ' · рассылка ожидает повтора'
        buttons = InlineKeyboardMarkup([[_button('Повторить рассылку', f'p:approve:{key}')]])
    await _text(bot, chat, f'{title}\n\n{draft.body}', markup=buttons)


def metrics_text(metrics: dict) -> str:
    mail = '—' if metrics['mail_percent'] is None else f'{metrics["mail_percent"]:g}%'
    seconds = '—' if metrics['protocol_seconds'] is None else f'{metrics["protocol_seconds"]:g} с'
    tasks = metrics['tasks']
    first = f'{tasks["closed_first"]}/{tasks["closed"]}' if tasks['closed'] else 'нет закрытых поручений'
    return (f'Неделя с {metrics["week_start"]:%d.%m}\n'
            f'Оценка освобождённого времени · {metrics["hours"]:g} ч\n'
            f'Письма без решения руководителя · {mail} ({metrics["mail_autonomous"]}/{metrics["mail_total"]})\n'
            f'От конца встречи до черновика · {seconds}\n'
            f'Поручения с первой встречи · {first}\n'
            f'Выучено правок · {metrics["corrections"]}')


class TelegramUI:
    def __init__(self, settings: Settings, transcribe: Transcribe,
                 providers: tuple[ChatProvider, ...] | None = None) -> None:
        self.settings = settings
        self.transcribe = transcribe
        self.providers = chat_providers(settings.env()) if providers is None else providers

    async def service(self, update: Update) -> Service | None:
        chat = update.effective_chat
        if chat is None or chat.type != ChatType.PRIVATE:
            return None
        profile = self.settings.chats().get(chat.id)
        if profile is None:
            return None
        return await asyncio.to_thread(Service, self.settings, profile)

    async def command(self, update: Update, context: Context) -> None:
        service = await self.service(update)
        if service is None or update.effective_message is None:
            return
        chat = update.effective_chat.id
        name, *arguments = update.effective_message.text.split(maxsplit=1)
        command = name.split('@')[0].lower()
        if command == '/start':
            await _text(context.bot, chat,
                        f'Здравствуйте! Я ИИ-помощник руководителя ({service.profile.name}). '
                        'Каждое утро присылаю план дня, выношу спорные письма на решение, '
                        'готовлю протоколы встреч на утверждение.\n\n'
                        'Задайте вопрос текстом, голосом или через /ask.\n'
                        '/reset — начать диалог заново\n'
                        '/plan — план на сегодня\n/protocol — протоколы на утверждение\n'
                        '/metrics — сколько времени сэкономлено\n/profile — мои правила')
            await send_plan(context.bot, chat, service)
        elif command == '/plan':
            await send_plan(context.bot, chat, service)
        elif command == '/ask':
            if arguments:
                await self._ask(context.bot, chat, service, arguments[0])
            else:
                await _text(context.bot, chat, 'Напишите вопрос после /ask. Например, /ask что у меня срочного сегодня?')
        elif command == '/reset':
            await asyncio.to_thread(service.reset_chat)
            await _text(context.bot, chat, 'История диалога и неподтверждённые предложения очищены.')
        elif command == '/metrics':
            await _text(context.bot, chat, metrics_text(await asyncio.to_thread(service.metrics)))
        elif command == '/protocol':
            drafts = await asyncio.to_thread(service.drafts)
            if not drafts:
                await _text(context.bot, chat, 'Протоколов на утверждение пока нет.')
            for draft in drafts:
                await send_draft(context.bot, chat, service, draft)
                await asyncio.to_thread(service.mark_announced, draft.id)
        elif command == '/profile':
            profile = service.profile
            goals = '\n'.join(f'• {goal}' for goal in profile.goals)
            await _text(context.bot, chat,
                        f'{profile.name} · {profile.id}\n'
                        f'План в {profile.morning_at:%H:%M} · {profile.timezone}\n'
                        f'Лимит разового расхода · {profile.expense_limit_rub} ₽\n'
                        f'{profile.style}\n{goals}')

    async def _prompt(self, bot: Bot, chat: int, context: Context, intent: tuple, prompt: str) -> None:
        message = await _send(bot, chat, escape(prompt), reply_markup=ForceReply(selective=True))
        context.chat_data['edit'] = (*intent, message.message_id)

    async def _ask(self, bot: Bot, chat: int, service: Service, question: str) -> None:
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
        if reply.commitments:
            await _text(bot, chat, '\n'.join(reply.commitments))
        for key, subject, draft in reply.mail_offers:
            keyboard = InlineKeyboardMarkup([[_button('Отправить этот ответ', f's:reply:{key}:{_scope(service)}')]])
            await _text(bot, chat, f'{subject}\n\n{draft}', markup=keyboard)
        for key, preview in reply.reminders:
            keyboard = InlineKeyboardMarkup([[_button('Напомнить', f'r:remind:{key}:{_scope(service)}')]])
            await _text(bot, chat, preview, markup=keyboard)

    async def callback(self, update: Update, context: Context) -> None:
        query = update.callback_query
        service = await self.service(update)
        if service is None:
            await query.answer()
            return
        await query.answer()
        chat = update.effective_chat.id
        kind, operation, key, *version, scope = query.data.split(':')
        if scope != _scope(service):
            await _text(context.bot, chat, 'Кнопка относится к другому профилю или прогону.')
            return
        try:
            if kind in ('s', 'r'):
                handler = service.confirm_mail_offer if kind == 's' else service.confirm_meeting_reminder
                result = await asyncio.to_thread(handler, key)
                await _text(context.bot, chat, result)
                return
            item = int(key)
            if kind == 'a':
                result = await asyncio.to_thread(service.confirm_chat_action, item)
                await query.edit_message_reply_markup(reply_markup=None)
                await _text(context.bot, chat, result)
            elif kind == 'm' and operation == 'edit':
                await self._prompt(context.bot, chat, context, ('mail', item, 0, scope),
                                   'Напишите правило: «в сводку», «всегда ко мне», «игнорировать», '
                                   '«авто» или «делегировать sales». Комментарий можно добавить после |.')
            elif kind == 'm' and operation == 'delegate':
                routes = ', '.join(service.profile.routes)
                await self._prompt(context.bot, chat, context, ('delegate', item, 0, scope),
                                   f'Укажите ID или полное имя сотрудника либо маршрут из профиля: {routes}.')
            elif kind == 'm':
                result = await asyncio.to_thread(service.resolve_mail, item, operation)
                await query.edit_message_reply_markup(reply_markup=None)
                await _text(context.bot, chat, result)
            elif operation == 'edit':
                await self._prompt(context.bot, chat, context, ('protocol', item, int(version[0]), scope),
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
        intent = context.chat_data.get('edit')
        if intent and intent[3] != _scope(service):
            context.chat_data.pop('edit', None)
            intent = None
        if intent and message.reply_to_message and message.reply_to_message.message_id != intent[4]:
            return
        chat = update.effective_chat.id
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
                rule = await asyncio.to_thread(service.correct_mail, item, text)
                await _text(context.bot, chat, f'Запомнил правило.\n{rule}')
            else:
                result = await asyncio.to_thread(service.resolve_mail, item, 'delegate', text)
                await _text(context.bot, chat, result)
            context.chat_data.pop('edit', None)
        except ValueError as exc:
            await _text(context.bot, chat, str(exc))


async def tick_chat(bot: Bot, settings: Settings, chat: int, profile: str,
                    now: datetime | None = None) -> None:
    service = await asyncio.to_thread(Service, settings, profile, **({'clock': lambda: now} if now else {}))
    for draft in await asyncio.to_thread(service.drafts, unannounced=True):
        await send_draft(bot, chat, service, draft)
        await asyncio.to_thread(service.mark_announced, draft.id)
    instant = now or service.clock()
    local = instant.astimezone(service.profile.timezone)
    if not settings.demo and local.time() >= service.profile.morning_at:
        if not await asyncio.to_thread(service.morning_sent, local.date()):
            await asyncio.to_thread(service.remind, local.date())
            await send_plan(bot, chat, service)
            await asyncio.to_thread(service.morning_sent, local.date(), mark=True)
    if not settings.demo:
        await asyncio.to_thread(service.ingest)


async def _schedule(application: Application, settings: Settings) -> None:
    while True:
        try:
            jobs = await asyncio.gather(*(
                tick_chat(application.bot, settings, chat, profile)
                for chat, profile in settings.chats().items()
            ), return_exceptions=True)
            for result in jobs:
                if isinstance(result, Exception):
                    LOG.warning('Ошибка планировщика: %s', type(result).__name__)
        except ValueError as exc:
            LOG.warning('%s', exc)
        await asyncio.sleep(15)


def build_application(settings: Settings, transcribe: Transcribe | None = None) -> Application:
    config = settings.env()
    token = settings.dotenv().get('TELEGRAM_BOT_TOKEN')
    if not token or not settings.chats():
        raise ValueError('Заполните TELEGRAM_BOT_TOKEN и TELEGRAM_CHATS в .env.')
    ui = TelegramUI(settings, transcribe or Deepgram(config.get('DEEPGRAM_API_KEY') or ''))

    async def start(application: Application) -> None:
        application.bot_data['scheduler'] = asyncio.create_task(_schedule(application, settings))

    async def stop(application: Application) -> None:
        task = application.bot_data.pop('scheduler', None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def report_error(update: object, context: Context) -> None:
        LOG.error('Ошибка Telegram: %s', type(context.error).__name__)
        if isinstance(update, Update) and update.effective_chat:
            if update.effective_chat.id in settings.chats():
                await _text(context.bot, update.effective_chat.id, 'Действие прервалось. Повторите попытку.')

    app = (Application.builder().token(token).defaults(Defaults(parse_mode=ParseMode.HTML))
           .post_init(start).post_stop(stop).post_shutdown(stop).build())
    app.add_handler(CommandHandler(['start', 'plan', 'metrics', 'protocol', 'profile', 'ask', 'reset'], ui.command))
    app.add_handler(CallbackQueryHandler(
        ui.callback, pattern=r'^(?:m:(?:approve|reject|delegate|edit):\d+|p:(?:approve|edit):\d+:\d+'
                             r'|a:confirm:\d+|(?:s:reply|r:remind):[0-9a-f]{24}):[0-9a-f]{10}$'))
    app.add_handler(MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.VOICE, ui.edit))
    app.add_error_handler(report_error)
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
