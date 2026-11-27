"""Telegram entry points and delivery for assignments from a leader's voice."""
from __future__ import annotations

import asyncio
import logging
import re
from contextlib import suppress

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatType
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, MessageHandler, filters

from .caldav_calendar import CalendarError
from .meeting_assignment_parse import Clarify
from .assignee_reply import ANSWER, understand
from .meeting_assignments import FOLLOWUP_PREFIX, MeetingAssignments, Plan, when
from .process_lock import process_lock
from .service import Service
from .topics import Destination, Event, Workspace

LOG = logging.getLogger(__name__)
_LOCKS: dict[tuple, asyncio.Lock] = {}
_CALLBACK = re.compile(r'^v:(open|auto|edit|send):(\d+):(\d+):([0-9a-f]{10})$')
_TOKEN = re.compile(r'^voice_([a-zA-Z0-9_-]{24})$')


def _markup(*buttons):
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=data) for label, data in buttons]])


def protocol_button(item: int, revision: int, scope: str) -> InlineKeyboardButton:
    return InlineKeyboardButton('Раздать поручения', callback_data=f'v:open:{item}:{revision}:{scope}')


def quick_button(item: int, revision: int, scope: str) -> InlineKeyboardButton:
    return InlineKeyboardButton('⚡ Раздать в Телеграм + в календарь', callback_data=f'v:auto:{item}:{revision}:{scope}')


def _lock(service: Service) -> asyncio.Lock:
    key = asyncio.get_running_loop(), service.directory.resolve()
    return _LOCKS.setdefault(key, asyncio.Lock())


def _parts(chat):
    if isinstance(chat, Destination):
        return chat.chat_id, chat.thread_id
    return chat, 0


def _target(chat, thread):
    return Destination(chat, thread) if thread else chat


async def _plain(bot, target, body, *, markup=None):
    from .bot import _send

    return await _send(bot, target, body, parse_mode=None, reply_markup=markup)


async def _send_to_employee(bot, row, text, *, workspace: Workspace | None):
    if row['telegram_chat_id'] is not None:
        try:
            message = await _plain(bot, row['telegram_chat_id'], text)
        except Forbidden:
            pass
        except BadRequest as exc:
            if 'chat not found' not in str(exc).casefold():
                raise
        else:
            return row['telegram_chat_id'], message.message_id, False
    if workspace and workspace.team is None:
        raise TelegramError('Тема «Команда» недоступна.')
    topic = workspace.team if workspace else _target(row['topic_chat'], row['topic_thread'])
    message = await _plain(bot, topic, f'Кому · {row["assignee_name"]}\n{text}')
    chat, _ = _parts(topic)
    return chat, message.message_id, True


def _report(plan: Plan, calendar: str) -> str:
    names = ', '.join(dict.fromkeys(task.name for task in plan.tasks))
    return (f'Поручения и приглашения отправлены · {names}. Встреча {when(plan.start)} {calendar}. '
            f'В {plan.check:%H:%M} соберу ответы, кто промолчит — напомню.')


def delivery_lock(service: Service):
    return process_lock(service.directory / '.meeting-assignments.lock')


async def drain(bot, service: Service, *, workspace: Workspace | None = None,
                protocol: int | None = None) -> None:
    """Retry confirmed deliveries using their stored destination and per-message receipts."""
    flow = MeetingAssignments(service)
    async with _lock(service), delivery_lock(service):
        pending = await asyncio.to_thread(flow.pending, protocol)
        for row in pending:
            try:
                chat, message, used_fallback = await _send_to_employee(bot, row, row['text'], workspace=workspace)
            except TelegramError as exc:
                LOG.warning('Доставка поручения со встречи: %s', type(exc).__name__)
                continue
            await asyncio.to_thread(flow.delivered, row['task'], chat, message, fallback=used_fallback)

        reports = await asyncio.to_thread(flow.pending_reports, protocol)
        if not (pending or reports):
            return
        await asyncio.to_thread(flow.materialize)
        try:
            await asyncio.to_thread(service.flush_calendar)
        except CalendarError:
            calendar = 'поставлена в очередь календаря'
        else:
            calendar = 'в календаре'
        for row in reports:
            plan = Plan.from_row(row)
            target = _target(row['report_chat'], row['report_thread'])
            try:
                message = await _plain(bot, target, _report(plan, calendar))
            except TelegramError as exc:
                LOG.warning('Итог рассылки поручений: %s', type(exc).__name__)
                continue
            await asyncio.to_thread(flow.report_sent, plan.protocol, row['report_chat'], message.message_id)


async def send_notice(bot, owner: int, service: Service, notice, *, workspace: Workspace | None = None) -> bool:
    if not notice.task_id.startswith(FOLLOWUP_PREFIX):
        return False
    from .bot import send_followup_notice

    flow = MeetingAssignments(service)
    async with _lock(service), delivery_lock(service):
        if not await asyncio.to_thread(flow.notice_pending, notice.id):
            return True
        if notice.kind == 'reminder':
            row = await asyncio.to_thread(flow.recipient, notice.task_id)
            if row['delivered_chat'] is None:
                return True
            text = (f'{notice.text} Ответь на это сообщение, чтобы я увидел статус.\n'
                    f'{service.profile.name} · передано ИИ-помощником.')
            try:
                chat, message, fallback = await _send_to_employee(bot, row, text, workspace=workspace)
            except TelegramError as exc:
                LOG.warning('Напоминание о поручении со встречи: %s', type(exc).__name__)
                return True
            await asyncio.to_thread(flow.reminder_delivered, notice.task_id, chat, message, notice.id,
                                    fallback=fallback, text=text)
        else:
            message = await send_followup_notice(bot, owner, service, notice)
            await asyncio.to_thread(flow.notice_sent, notice.id, owner, message.message_id)
    return True


class TelegramMeetingAssignments:
    def __init__(self, ui) -> None:
        self.ui = ui

    async def _owner_service(self, update):
        location = self.ui.location(update)
        user = update.effective_user
        if location is None or not user or user.is_bot or self.ui.settings.chats().get(user.id) != location[1]:
            return None
        return await self.ui.service(update)

    async def _workspace_service(self):
        settings = self.ui.settings
        profile = settings.chats().get(settings.topic_owner) or (
            settings.dataset_profile if settings.dataset_profile in settings.chats().values() else None
        )
        return await asyncio.to_thread(Service, settings, profile) if profile else None

    async def command(self, update, context) -> None:
        from .bot import _text

        message, chat = update.effective_message, update.effective_chat
        command, _, arguments = message.text.partition(' ')
        name = command.split('@')[0].lower()
        if name == '/start':
            if not (arguments.startswith('voice_') and chat.type == ChatType.PRIVATE):
                return
            try:
                token = _TOKEN.fullmatch(arguments.strip())
                service = await self._workspace_service()
                if token is None or service is None:
                    raise ValueError('Ссылка на привязку недоступна. Попросите руководителя выпустить новую.')
                person = await asyncio.to_thread(MeetingAssignments(service).bind, token[1], chat.id)
                await _text(context.bot, chat.id, f'Вы вошли как {person.name}. '
                            'Поручения будут приходить сюда. Чтобы сообщить результат, ответьте на сообщение бота.')
            except ValueError as exc:
                await _text(context.bot, chat.id, str(exc))
        elif service := await self._owner_service(update):
            if chat.type != ChatType.PRIVATE:
                await _text(context.bot, self.ui.target(update), 'Выпустите ссылку в личном чате с ботом.')
            elif service.profile.id != self.ui.settings.chats().get(
                self.ui.settings.topic_owner, self.ui.settings.dataset_profile
            ):
                await _text(context.bot, chat.id, 'Привязки сотрудников доступны владельцу рабочего пространства.')
            else:
                try:
                    person, token = await asyncio.to_thread(MeetingAssignments(service).invite, arguments.strip())
                    url = f'https://t.me/{(await context.bot.get_me()).username}?start={token}'
                    await _text(context.bot, chat.id, f'{person}\nПередайте сотруднику эту одноразовую ссылку. '
                                f'Она действует 24 часа.\n{url}')
                except ValueError as exc:
                    await _text(context.bot, chat.id, str(exc))
        raise ApplicationHandlerStop

    async def callback(self, update, context) -> None:
        from .bot import _scope, _text

        query = update.callback_query
        service = await self._owner_service(update)
        if service is None:
            await query.answer('Эта кнопка доступна руководителю.', show_alert=True)
            raise ApplicationHandlerStop
        await query.answer()
        chat = self.ui.target(update)
        _, operation, item, revision, scope = query.data.split(':')
        item, revision = int(item), int(revision)
        flow = MeetingAssignments(service)
        key = self.ui.state_key(update, 'voice_assignment')
        try:
            if scope != _scope(service):
                raise ValueError('Кнопка относится к другому профилю или прогону.')
            if operation == 'auto':
                # Одна кнопка — сразу всё: поручения из протокола, рассылка, Google Календарь. Без промежуточной карточки.
                text = await asyncio.to_thread(flow.quick_order, item, revision)
                plan = await asyncio.to_thread(flow.save, item, revision, text)
                await _plain(context.bot, chat, plan.render(service.profile.name), markup=None)
                revision, operation = plan.revision, 'send'
            if operation == 'send':
                workspace = self.ui.workspace if update.effective_user.id == self.ui.settings.topic_owner else None
                if workspace and workspace.team is None:
                    raise ValueError('Тема «Команда» недоступна. Проверьте право бота на управление темами.')
                target = workspace.team if workspace else chat
                report_chat, report_thread = _parts(chat)
                task_chat, task_thread = _parts(target)
                await asyncio.to_thread(flow.confirm, item, revision, report_chat=report_chat,
                                        report_thread=report_thread, task_chat=task_chat, task_thread=task_thread)
                context.chat_data.pop(key, None)
                with suppress(TelegramError):
                    await query.edit_message_reply_markup(reply_markup=None)
                await asyncio.to_thread(service.flush_demo_mail)
                await drain(context.bot, service, workspace=workspace, protocol=item)
            else:
                if operation == 'edit':
                    plan = await asyncio.to_thread(flow.plan, item, revision)
                    if plan.sent:
                        raise ValueError('Поручения по этому протоколу уже подтверждены.')
                    revision = plan.source_revision
                prompt = ('Пришлите весь обновлённый список и день встречи, голосом или текстом.' if operation == 'edit'
                          else 'Назовите исполнителей, задачи и день следующей встречи, голосом или текстом.')
                reply = await _plain(context.bot, chat, prompt, markup=None)
                context.chat_data[key] = (item, revision, reply.message_id, None, None)
        except (ValueError, CalendarError) as exc:
            await _text(context.bot, chat, str(exc))
        raise ApplicationHandlerStop

    async def _read(self, message) -> str:
        if not message.voice:
            return (message.text or '').strip()
        if (message.voice.file_size or 0) > 20_000_000:
            raise ValueError('Голосовое сообщение слишком большое. Отправьте короткую запись.')
        audio = await message.voice.get_file()
        return (await self.ui.transcribe(bytes(await audio.download_as_bytearray()))).strip()

    async def message(self, update, context) -> None:
        from .bot import _scope, _text

        message, chat = update.effective_message, update.effective_chat
        user = update.effective_user
        original = getattr(message, 'reply_to_message', None)
        quoted = getattr(original, 'message_id', None)
        if not user or user.is_bot:
            return
        workspace = self.ui.workspace
        thread = getattr(message, 'message_thread_id', None) or 0
        in_tasks = workspace and chat.id == workspace.chat_id and thread == workspace.thread_id(Event.ASSIGNEE_REPLY)
        in_team = bool(workspace and workspace.team == Destination(chat.id, thread))
        if (in_tasks or in_team) and getattr(original, 'message_thread_id', thread) != thread:
            return
        if (chat.type == ChatType.PRIVATE or in_tasks or in_team) and (service := await self._workspace_service()):
            await self._employee_reply(update, context, service, quoted, thread, team=in_team)
        if in_team:
            return

        service = await self._owner_service(update)
        if service is None:
            return
        key = self.ui.state_key(update, 'voice_assignment')
        state = context.chat_data.get(key)
        in_meetings = workspace and chat.id == workspace.chat_id and thread == workspace.thread_id(Event.PROTOCOL_APPROVAL)
        edit = context.chat_data.get(self.ui.state_key(update, 'edit'))
        if edit and edit[3] == _scope(service) and quoted == edit[4]:
            return
        if not state and not in_meetings and quoted is None:
            return
        flow = MeetingAssignments(service)
        reply_state = state and (quoted is None or quoted == state[2])
        if reply_state:
            item, revision, _, original, clarify = state
        else:
            protocol = await asyncio.to_thread(flow.protocol_for_message, chat.id, thread, quoted)
            if protocol is None:
                return
            item, revision = protocol
            original, clarify = None, None
        target = _target(chat.id, thread)
        try:
            text = await self._read(message)
            if clarify and text:
                # A complete replacement can be sent instead of a short answer.
                candidate = text if re.search(r'[-—–:]\s*[а-яё]', text, re.I) else clarify.apply(original, text)
            else:
                candidate = text
            plan = await asyncio.to_thread(flow.save, item, revision, candidate)
            scope = _scope(service)
            markup = _markup(('Отправить всё', f'v:send:{item}:{plan.revision}:{scope}'),
                             ('Поправить', f'v:edit:{item}:{plan.revision}:{scope}'))
            card = plan.render(service.profile.name)
            await _plain(context.bot, target, card, markup=markup)
            context.chat_data.pop(key, None)
        except Clarify as exc:
            reply = await _plain(context.bot, target, str(exc), markup=None)
            context.chat_data[key] = (item, revision, reply.message_id, candidate, exc)
        except ValueError as exc:
            await _text(context.bot, target, str(exc))
        raise ApplicationHandlerStop

    async def _employee_reply(self, update, context, service, quoted, thread, *, team: bool) -> None:
        message, chat, user = update.effective_message, update.effective_chat, update.effective_user
        flow = MeetingAssignments(service)
        tasks = await asyncio.to_thread(flow.reply_tasks, user.id, chat.id, quoted, team=team)
        if team and not tasks:
            # A plain message in the team topic (no reply) still answers the newest open assignment.
            latest = await asyncio.to_thread(flow.latest_team_tasks, chat.id)
            if len(latest) == 1:
                tasks, quoted = (latest[0][0],), latest[0][1]
            elif latest:
                tasks = tuple(task for task, _ in latest)
        if tasks is None or (chat.id != user.id and not tasks):
            return
        target = _target(chat.id, thread)
        if len(tasks) != 1:
            if tasks:
                await _plain(context.bot, target, 'Ответьте на сообщение с нужным поручением, чтобы привязать статус.')
            else:
                # Открытого поручения нет («ок» на письмо-делегирование, вопрос после закрытия) — не молчим.
                await self._forward_to_leader(context, service, message, original=getattr(message, 'reply_to_message', None))
            raise ApplicationHandlerStop
        try:
            text = await self._read(message)
            title, name = await asyncio.to_thread(flow.task_brief, tasks[0])
            understood = await asyncio.to_thread(understand, text, title=title, name=name,
                                                 settings=service.settings.env())
            async with _lock(service):
                await asyncio.to_thread(flow.reply, user.id, tasks[0], f'tg:{chat.id}:{message.message_id}', text,
                                        team_target=(chat.id, quoted) if team else None, understood=understood)
        except ValueError as exc:
            await _plain(context.bot, target, str(exc))
        else:
            await _plain(context.bot, target, ANSWER[understood.status])
        raise ApplicationHandlerStop

    async def _forward_to_leader(self, context, service, message, *, original) -> None:
        text = await self._read(message)
        quoted = ' '.join((getattr(original, 'text', None) or '').split())
        person = await asyncio.to_thread(MeetingAssignments(service).note_message, message.from_user.id, text or '',
                                         quoted)
        if not text or person is None:
            return
        workspace = self.ui.workspace
        about = f'\nВ ответ на: «{quoted[:160]}{"…" if len(quoted) > 160 else ""}»' if quoted else ''
        if workspace is not None:
            await _plain(context.bot, workspace.destination(Event.ASSIGNEE_REPLY),
                         f'💬 {person} пишет: {text}{about}', markup=None)
        answer = 'Передал Ивану.' if about else 'Открытых поручений у вас сейчас нет. Сообщение передал Ивану.'
        await _plain(context.bot, _target(message.chat.id, 0), answer, markup=None)


def register_handlers(app, ui) -> None:
    handler = TelegramMeetingAssignments(ui)
    app.add_handler(CommandHandler(['tasklink', 'start'], handler.command), group=-2)
    app.add_handler(CallbackQueryHandler(handler.callback, pattern=_CALLBACK), group=-2)
    app.add_handler(MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.VOICE, handler.message), group=-2)
