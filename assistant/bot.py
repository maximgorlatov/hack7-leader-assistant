from __future__ import annotations

import argparse
import asyncio
import os
import hashlib
import logging
import imaplib
import re
import sqlite3
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from html import escape, unescape
from pathlib import Path
from textwrap import wrap
from typing import TYPE_CHECKING

from telegram import Bot, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.constants import ChatAction as TelegramAction, ChatType, ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.request import BaseRequest, HTTPXRequest
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes, Defaults, MessageHandler, filters,
)

from .authority import format_rub
from .briefing import briefing_text
from .autonomy import DecisionKey, MailDecision, mail_decision_id
from .caldav_calendar import CalendarError
from .chat import ChatReply, answer_question
from .process_lock import process_lock
from .delivery import MailTransport
from .followup import FollowupNotice
from .imap_mail import MailboxError
from .mail_cards import (REWRITE_FAILED, MailCard, MailResponse, assignee_choices, assignee_token,
                         render_mail_card, rewrite_response)
from .mail_flow import MailFlow, QueueView, SECTION, PAGE_SIZE, QUESTIONS, line_for, pages
from .mail_groups import copies_label
from .mail_matrix import LABELS, Quadrant
from .metrics import ru_number
from .model_usage import track
from .meeting_assignments import MeetingAssignments
from . import meeting_assignment_telegram
from . import demo_dayplan
from .models import Action, Email, category_key, normalize
from .morning import (
    COMMITMENTS_TITLE, MorningPlan, compact_text, day_label, humanize_dates, render_plan_summary, render_telegram_html,
    telegram_html_pages, telegram_visible_text,
)
from .profile import Profile
from .profile_store import Profiles
from .providers import ChatProvider, ProviderError, chat_providers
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


@dataclass(frozen=True)
class MailInput:
    item: int
    revision: int
    message: int
    mode: str
    scope: str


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
    tokens = re.findall(r'</?(?:b|i|code|blockquote(?: expandable)?)>|&(?:amp|lt|gt|quot|#\d+|#x[0-9a-fA-F]+);|[\s\S]', text) if html else text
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
            parts.append(''.join([*current, *(f'</{tag.split()[0]}>' for tag in reversed(tags))]))
            current = [f'<{tag}>' for tag in tags]
            size = 0
        current.append(token)
        size += units
    parts.append(''.join(current))
    return tuple(parts)


async def _send(bot: Bot, chat: Target, text: str, **kwargs):
    if isinstance(chat, Destination):
        if chat.thread_id:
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


async def _text(bot: Bot, chat: Target, text: str, *, markup=None):
    chunks = []
    while text:
        boundary = len(text)
        if boundary > 1900:
            split = text.rfind('\n', 1, 1900)
            boundary = split + 1 if split >= 0 else 1900
        chunks.append(escape(text[:boundary], quote=False))
        text = text[boundary:]
    message = None
    for index, part in enumerate(chunks):
        message = await _send(bot, chat, part, parse_mode=ParseMode.HTML,
                              reply_markup=markup if index == len(chunks) - 1 else None)
    return message


async def _typing(bot: Bot, chat: Target) -> None:
    options = {}
    if isinstance(chat, Destination):
        options['message_thread_id'] = chat.thread_id
        chat = chat.chat_id
    while True:
        with suppress(TelegramError):
            await bot.send_chat_action(chat, TelegramAction.TYPING, **options)
        await asyncio.sleep(4)


def _mail_reason(card: MailCard) -> str:
    mail, decision = card.mail, card.decision
    if card.response.assignee:
        return 'нужен ответственный за следующий шаг'
    if decision.action == Action.IGNORE:
        return 'Не отвечать · рассылка'
    if decision.action == Action.DIGEST:
        return 'Оставить в сводке · письмо для сведения'
    category = category_key(mail.category)
    reason = next((reason for reason in (MONEY, PEOPLE, CUSTOMER, MANAGEMENT, EXTERNAL)
                   if decision.reason.startswith(reason)), REQUIRED_APPROVAL.get(category))
    if 'Для писем от ' in decision.reason:
        note = decision.reason.partition('» — спросить руководителя. ')[2]
        if note:
            return note
    reasons = {
        MONEY: 'нужно согласовать бюджет или условия',
        PEOPLE: 'кадровый вопрос требует твоего решения',
        MANAGEMENT: 'важно сверить ответ руководству',
        CUSTOMER: 'важно сверить условия для клиента',
        EXTERNAL: 'нужно согласовать внешнее обязательство',
    }
    if category in {'приглашение', 'выступление', 'внешнее_выступление'}:
        return 'организаторам нужно решение по приглашению'
    if category == 'клиент' or normalize(mail.sender_role) == 'клиент':
        return reasons[CUSTOMER]
    return reasons.get(reason, 'отправитель ждёт решения по письму')


def _card_markup(service: Service, card: MailCard, **kwargs):
    return render_mail_card(card, service.organization(), service.profile.timezone, _scope(service),
                            draft=card.mail.imap and service._reply_is_draft(card.mail, card.response.cc),
                            reason=_mail_reason(card), **kwargs)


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
    if (workspace is not None and expanded_day is None and service.settings.demo
            and demo_dayplan.PATH.is_file()):
        # Демо-съёмка: закреплённый план = демо-план на сегодня, планировщик его не перетирает.
        path = workspace.plan_path or service.directory / 'telegram-plan.json'
        await workspace.publish_plan(bot, path, demo_dayplan.render(demo_dayplan.load()))
        return
    plan, ids = prepared if prepared is not None else await asyncio.to_thread(service.plan, expanded_day)
    parts = render_telegram_html(plan)
    scope = _scope(service)
    if workspace is not None:
        chat = workspace.destination(Event.DAY_PLAN_UPDATED)
        if expanded_day is None:
            if len(parts) > 1:
                buttons = InlineKeyboardMarkup(
                    [[_button('Показать всё', f'd:expand:{plan.today.isoformat()}:{scope}')], *_plan_links(plan, scope)],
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
            buttons = InlineKeyboardMarkup([[_button('Показать всё', f'd:expand:{plan.today.isoformat()}:{scope}')],
                                            *_plan_links(plan, scope)])
            await _send(bot, chat, render_plan_summary(plan), parse_mode=ParseMode.HTML, reply_markup=buttons)
            return
    reminders = _plan_reminders(plan, scope) if interactive else None
    for index, part in enumerate(parts):
        markup = reminders if index == len(parts) - 1 else None
        await _send(bot, chat, part, parse_mode=ParseMode.HTML, reply_markup=markup)
    if workspace is not None or not cards:
        return
    for mail, _ in plan.approvals:
        try:
            card = await asyncio.to_thread(service.mail_card, ids[mail.id])
        except ValueError:
            continue
        await send_mail_card(bot, chat, service, card)


def _plan_reminders(plan, scope: str):
    rows = [
        [_button(f'🔔 Напомнить · {compact_text(item.task_title, 40)}', f'r:remind:{item.key}:{scope}')]
        for item in plan.meeting_reminders
    ]
    rows.extend(_plan_links(plan, scope))
    return InlineKeyboardMarkup(rows) if rows else None


def _plan_links(plan: MorningPlan, scope: str):
    if not plan.protection_offered:
        return []
    return [[_button('Защитить время', f'k:show:{plan.today.isoformat()}:{scope}'),
             _button('Часы за неделю', f'h:hours:0:{scope}')]]


async def send_protection(bot: Bot, chat: Target, service: Service, week: date) -> None:
    blocks = await asyncio.to_thread(service.protected_proposals, week)
    scope = _scope(service)
    next_week = week + timedelta(days=7)
    buttons = [[_button('Следующая неделя', f'k:show:{next_week.isoformat()}:{scope}')]]
    if not blocks:
        await _text(bot, chat, 'На эту неделю нет свободных блоков для добавления по настройкам профиля.',
                    markup=InlineKeyboardMarkup(buttons))
        return
    lines = ['Свободные слоты под стратегию и 1:1']
    for block in blocks:
        lines.append(f'• {day_label(block.start.date())} · {block.start:%H:%M}–{block.end:%H:%M} · {block.title}')
    key = service.protection_key(blocks)
    buttons.insert(0, [_button('Поставить блоки', f'k:add:{week.isoformat()}:{key}:{scope}')])
    for block in {block.employee: block for block in blocks if block.employee}.values():
        selector = block.employee
        token = hashlib.sha256(selector.encode()).hexdigest()[:12]
        buttons.append([_button(f'Сводка · {compact_text(block.title.removeprefix("1:1 с "), 32)}',
                                f'b:brief:{token}:{scope}')])
    await _text(bot, chat, '\n'.join(lines), markup=InlineKeyboardMarkup(buttons))


async def send_assignment_board(bot: Bot, chat: Target, service: Service, page: int = 0) -> None:
    tasks = await asyncio.to_thread(service.assignment_board)
    today = service.today()
    scope = _scope(service)
    labels = ('Просрочено', 'Сегодня', 'В срок', 'Без срока')
    def status(task):
        due, _ = task.deadline
        return 3 if due is None else 0 if due < today else 1 if due == today else 2

    counts = [sum(status(task) == index for task in tasks) for index in range(len(labels))]
    start = max(0, min(page * 5, ((len(tasks) - 1) // 5) * 5))
    lines = ['Поручения и контроль', ' · '.join(f'{label} {count}' for label, count in zip(labels, counts)), '',
             '№ | Статус | Срок | Исполнитель · Поручение']
    buttons = []
    for number, task in enumerate(tasks[start:start + 5], start + 1):
        due, _ = task.deadline
        lines.append(f'{number} | {labels[status(task)]} | {day_label(due) if due else "—"} | '
                     f'{task.owner or "—"} · {compact_text(task.title, 110)}')
        buttons.append([_button(f'{number} · {label}', f'j:{command}:{task.id}:{scope}')
                        for label, command in (('Продлить', 'move'), ('Напомнить', 'remind'), ('Закрыть', 'close'))])
    if not tasks:
        lines[-1] = 'Открытых поручений нет.'
    paging = []
    if start:
        paging.append(_button('‹ Назад', f'j:page:{start // 5 - 1}:{scope}'))
    if start + 5 < len(tasks):
        paging.append(_button('Далее ›', f'j:page:{start // 5 + 1}:{scope}'))
    if paging:
        buttons.append(paging)
    await _text(bot, chat, '\n'.join(lines), markup=InlineKeyboardMarkup(buttons) if buttons else None)


async def send_mail_card(bot: Bot, chat: Target, service: Service, card: MailCard, *, status: str = '') -> None:
    text, keyboard = _card_markup(service, card, status=status)
    await _send(bot, chat, text, parse_mode=ParseMode.HTML, reply_markup=keyboard, disable_web_page_preview=True)


async def send_mail_summary(bot: Bot, chat: Target, service: Service, mail: Email, decision: Decision,
                            count: int) -> None:
    proposal = MailDecision(DecisionKey('reply', 'summary'), mail.subject or 'Без темы')
    card = MailCard(0, mail, decision, count, proposal, MailResponse(''))
    await send_mail_card(bot, chat, service, card,
                         status='Без ответа' if decision.action == Action.IGNORE else 'В сводке')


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
    if draft.leader_absent:
        row.append(meeting_assignment_telegram.protocol_button(draft.id, draft.revision, _scope(service)))
    rows = [row] if row else []
    if draft.leader_absent:
        rows.insert(0, [meeting_assignment_telegram.quick_button(draft.id, draft.revision, _scope(service))])
    pages = telegram_html_pages([*title.splitlines(), '', *_protocol_lines(draft.body)])
    for index, part in enumerate(pages):
        last = index == len(pages) - 1
        message = await _send(bot, chat, part, parse_mode=ParseMode.HTML,
                              reply_markup=InlineKeyboardMarkup(rows) if rows and last else None)
        if draft.leader_absent and message:
            chat_id, thread = (chat.chat_id, chat.thread_id) if isinstance(chat, Destination) else (chat, 0)
            await asyncio.to_thread(MeetingAssignments(service).protocol_message, chat_id, thread,
                                    message.message_id, draft.id)


async def send_welcome(bot: Bot, chat: Target, *, examples: tuple[str, ...] = ()) -> None:
    text = ('👋 <b>Ваш помощник</b>\n'
            'Задайте вопрос текстом, голосом или через /ask.\n\n'
            '☀️ /plan — план на сегодня\n'
            '📝 /protocol — протоколы на утверждение\n'
            '📊 /hours — освобождённые часы и стоимость\n'
            '✅ /tasks — поручения и контроль\n'
            '🗓 /protect — защита времени на неделю\n'
            '👥 /brief &lt;имя&gt; — сводка к 1:1\n'
            '👤 /profile — ваш профиль\n'
            '/reset — начать диалог заново')
    if examples:
        text += '\n\n' + '\n'.join(f'• {escape(question, quote=False)}' for question in examples)
    await _send(bot, chat, text, parse_mode=ParseMode.HTML)


def metrics_text(metrics: dict, *, telegram: bool = False, legacy: bool = False) -> str:
    total = metrics['mail_total']
    autonomous = metrics['mail_autonomous']
    mail = f'{ru_number(metrics["mail_percent"])}%' if metrics['mail_percent'] is not None else '—'
    seconds = '—' if metrics['telegram_median'] is None else f'{ru_number(metrics["telegram_median"])} с'
    tasks = metrics['tasks']
    first = f'{tasks["closed_first"]}/{tasks["closed"]}' if tasks['closed'] else '—'
    title = f'Неделя с {day_label(metrics["week_start"], full=True)}'
    if telegram:
        title = f'📊 <b>{title}</b>'
    rates = metrics['assumptions']
    labels = (('mail', 'Письма без вашего участия', rates.minutes_per_email),
              ('protocol', 'Черновики протоколов', rates.minutes_per_protocol),
              ('plan', 'Доставленные утренние планы', rates.minutes_per_plan),
              ('meeting', 'Делегированные встречи', rates.minutes_per_meeting))
    rows = [title, '', f'⏱ Экономия времени (оценка) · {ru_number(metrics["hours"])} ч']
    for key, label, rate in labels:
        rows.append(f'• {label} · {metrics["minutes_counts"][key]} × {rate} мин = '
                    f'{ru_number(metrics["minutes_by_kind"][key] / 60, ".2f")} ч')
    rows.extend(('', f'🔔 Напоминания · {metrics["reminders"]}',
                 f'✉️ Письма без вашего участия · {mail} ({autonomous}/{total})',
                 f'📝 Конец встречи → протокол в Telegram · медиана {seconds} ({metrics["telegram_protocols"]})',
                 f'✅ Закрыто с первой встречи · {first}', f'✏️ Сохранено правок · {metrics["corrections"]}',
                 '', f'Стоимость модели · {metrics["model_calls"]} вызовов, {metrics["total_tokens"]} известных токенов'))
    if legacy and metrics['protocol_seconds'] is not None:
        rows.append(f'От встречи до черновика · {ru_number(metrics["protocol_seconds"])} с')
    for key, label in (('mail', 'Письмо'), ('protocol', 'Протокол'), ('plan', 'План'), ('meeting', 'Встреча')):
        cost = metrics['costs'].get(key)
        if cost and cost['average'] is not None:
            amount = f'{ru_number(cost["average"], ".4f")} ₽ ({cost["priced"]}/{cost["items"]})'
        elif cost:
            amount = 'нет полного тарифа или разбивки токенов'
        else:
            amount = '0 ₽ за вызовы модели' if key == 'plan' else 'нет вызовов модели'
        manual = getattr(rates, f'minutes_per_{key}', 0)
        if rates.employee_hour_rub and manual:
            amount += f' · вручную ≈ {ru_number(manual * rates.employee_hour_rub / 60, ".2f")} ₽'
        rows.append(f'• {label} · {amount}')
    rate = rates.employee_hour_rub
    if rate:
        value = sum(metrics['minutes_by_kind'].values()) * rate / 60
        rows.append(f'Ставка сотрудника · {ru_number(rate)} ₽/ч · оценка сэкономленного времени '
                    f'{ru_number(value, ".2f")} ₽')
    if metrics['model_unpriced']:
        rows.append(f'Вызовов без полной цены · {metrics["model_unpriced"]}')
    return '\n'.join(rows)


def _profile_pages(profile: Profile) -> tuple[str, ...]:
    budget = format_rub(profile.expense_limit_rub * 100)
    timezone = escape(str(profile.timezone), quote=False)
    expenses = (f'Разовый расход без согласования · до {budget}'
                if profile.expense_limit_rub and not profile.require_expense_confirmation else 'Расходы требуют согласования')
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


def _flow_button(service: Service, label: str, action: str, key: str | int = 0) -> InlineKeyboardButton:
    return _button(label, f'l:{action}:{key}:{_scope(service)}')


MATRIX_SECTIONS = {'routine': Quadrant.ROUTINE, 'digestmatrix': Quadrant.DIGEST}


def _matrix_board(service: Service, state, summary) -> tuple[str, list[list[InlineKeyboardButton]]]:
    counts = Counter(line.lane for line in summary.lines)
    reviewed = sum(line.section == 'done' or line.lane in (1, 2) and line.section == 'delegated'
                   for line in summary.lines)
    count = len(summary.lines)
    heading = (f'Из {count} непрочитанных · разобрано вами {reviewed}' if reviewed else f'{count} непрочитанных')
    text = (f'<b>{heading}</b>\n'
            f'Важное · не срочное {counts[1]}  |  Важное · срочное {counts[2]}\n'
            f'Не важное · срочное {counts[3]}  |  Не важное · не срочное {counts[4]} (сам разобрал)'
            + (f'\nВопросов ко мне {counts[QUESTIONS]}' if counts[QUESTIONS] else ''))
    buttons = [
        [_flow_button(service, f'Важное · не срочное ({counts[1]})', 'open', 1),
         _flow_button(service, f'Важное · срочное ({counts[2]})', 'open', 2)],
        [_flow_button(service, f'Не важное · срочное ({counts[3]}, сам разобрал)', 'show', 'routine')],
        [_flow_button(service, f'Не важное · не срочное ({counts[4]}, сам разобрал)', 'show', 'digestmatrix')],
        [_flow_button(service, 'Разобрать по порядку', 'open'),
         _flow_button(service, f'Вопросы ({counts[QUESTIONS]})', 'open', QUESTIONS)],
    ]
    reviews = {line.review: line for line in reversed(summary.lines) if line.review}
    if reviews:
        buttons.append([_flow_button(service, f'Автопилот ({len(reviews)})', 'show', 'autopilot')])
    lane = MATRIX_SECTIONS.get(state.section)
    if lane or state.section == 'autopilot':
        title = LABELS[lane] if lane else 'Действия автопилота'
        lines = [line for line in summary.lines if line.lane == lane] if lane else list(reviews.values())
        section_pages = pages([line.text for line in lines], heading=f'{text}\n\n<b>{title}</b>')
        page = min(state.page, len(section_pages) - 1)
        text = section_pages[page] if lines else f'{section_pages[page]}\nПисем в этом квадранте пока нет.'
        nav = []
        if page:
            nav.append(_flow_button(service, '←', 'page', page - 1))
        if page + 1 < len(section_pages):
            nav.append(_flow_button(service, f'{page + 2}/{len(section_pages)} →', 'page', page + 1))
        buttons.append([*nav, _flow_button(service, 'Свернуть', 'hide')])
        if state.section == 'autopilot':
            buttons.extend([_flow_button(service, 'На проверку · ' + compact_text(line.text.split(' · ')[1], 31),
                                         'review', line.review)] for line in lines[page * PAGE_SIZE:(page + 1) * PAGE_SIZE])
    return text, buttons


async def _edit_flow_message(bot: Bot, chat: Destination, message: int, text: str, markup) -> bool:
    try:
        await bot.edit_message_text(chat_id=chat.chat_id, message_id=message, text=text, reply_markup=markup,
                                    parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    except BadRequest as exc:
        error = str(exc).casefold()
        if 'message to edit not found' in error:
            return False
        if 'message is not modified' not in error:
            raise
    return True


async def publish_mail_flow(bot: Bot, chat: Destination, service: Service, *, alerts: bool = True) -> int:
    flow = MailFlow(service, chat.chat_id, chat.thread_id)
    state = await asyncio.to_thread(flow.state)
    summary = await asyncio.to_thread(flow.summary)
    text = escape(summary.heading(), quote=False)
    buttons = [[_flow_button(service, f'Разобрать ({summary.waiting})', 'open')]]
    if service.settings.mail_matrix:
        text, buttons = _matrix_board(service, state, summary)
    elif state.section:
        section = [line for line in summary.lines if line.section == state.section]
        if state.section == 'auto':
            section += [line for line in summary.lines if line.section == 'delegated' and line.review]
        title = escape(SECTION[state.section], quote=False)
        section_pages = pages([line.text for line in section], heading=text + f'\n\n<b>{title}</b>')
        page = min(state.page, len(section_pages) - 1)
        text = section_pages[page]
        if not section:
            text += '\nПисем в этом разделе пока нет.'
        if len(section_pages) > 1:
            nav = []
            if page:
                nav.append(_flow_button(service, '←', 'page', page - 1))
            if page + 1 < len(section_pages):
                nav.append(_flow_button(service, f'{page + 2}/{len(section_pages)} →', 'page', page + 1))
            buttons.append(nav)
        sent_checks = set()
        for line in section[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
            if line.review and line.review not in sent_checks:
                sent_checks.add(line.review)
                buttons.append([_flow_button(service, 'На проверку · ' + compact_text(line.text.split(' · ')[1], 31),
                                             'review', line.review)])
        buttons.append([_flow_button(service, 'Свернуть', 'hide')])
    else:
        if any(line.section == 'auto' or line.review for line in summary.lines):
            first = [_flow_button(service, 'Ушло само', 'show', 'auto')]
        else:
            first = []
        if any(line.section == 'digest' for line in summary.lines):
            first.append(_flow_button(service, 'В сводку', 'show', 'digest'))
        if first:
            buttons.append(first)
        for section in ('delegated', 'done', 'later'):
            if any(line.section == section for line in summary.lines):
                buttons.append([_flow_button(service, SECTION[section], 'show', section)])
    markup = InlineKeyboardMarkup(buttons)
    digest = hashlib.sha256((text + markup.to_json()).encode()).hexdigest()
    identifier, pinned = state.summary, state.pinned
    if identifier and state.digest != digest and not await _edit_flow_message(bot, chat, identifier, text, markup):
        identifier, pinned = None, False
    if identifier is None:
        message = await _send(bot, chat, text, parse_mode=ParseMode.HTML, reply_markup=markup,
                              disable_notification=True)
        identifier = message.message_id
    if (identifier, pinned, digest) != (state.summary, state.pinned, state.digest):
        await asyncio.to_thread(flow.update, summary=identifier, pinned=pinned, digest=digest)
    if chat.thread_id and not pinned:
        if not await bot.pin_chat_message(chat_id=chat.chat_id, message_id=identifier, disable_notification=True):
            raise RuntimeError('Telegram не подтвердил закрепление сводки почты.')
        await asyncio.to_thread(flow.update, pinned=True)
    if alerts and not service.settings.mail_matrix:
        for line in summary.lines:
            key = f'urgent:{line.item}'
            if line.urgent and not await asyncio.to_thread(flow.alerted, key):
                await _send(bot, chat, '🔔 Срочное письмо\n' + escape(line.text, quote=False),
                            parse_mode=ParseMode.HTML,
                            reply_markup=InlineKeyboardMarkup([[_flow_button(service, 'Разобрать', 'open')]]))
                await asyncio.to_thread(service.mark_telegram_sent, key)
    return identifier


def _queue_message(service: Service, view: QueueView, *, page: int = 0, **kwargs):
    generation = view.state.generation
    buttons = []
    position = f'{view.state.position} из {view.state.position + view.remaining - 1}'
    if view.question:
        item, mail, count = view.question
        subject = escape(compact_text(mail.subject or 'Без темы', 180) + copies_label(count))
        sender = escape(compact_text(mail.from_name or mail.from_email, 100))
        body = escape(compact_text(mail.body, 2000) or 'В письме нет текста.', quote=False)
        text = (f'<b>{position} · Вопрос о квадранте</b>\n{sender}\n<b>{subject}</b>\n'
                f'<blockquote expandable>{body}</blockquote>\n{escape(view.mark.question)}\n'
                'Это письмо важное? Срочное?')
        choices = [_flow_button(service, label, 'class', f'{generation}.{item}.{quadrant.value}')
                   for quadrant, label in LABELS.items()]
        buttons.extend((choices[:2], choices[2:]))
    elif not view.cards:
        text = 'Очередь разобрана. Новые письма появятся в сводке.'
    elif len(view.cards) > 1:
        count = len(view.cards)
        first = view.cards[0]
        assignee = service.organization().resolve(first.response.assignee)
        title = f'Поручить · {assignee.name}' if assignee else 'Ответить по шаблону'
        end = view.state.position + count - 1
        total = view.state.position + view.remaining - 1
        heading = f'<b>{view.state.position}–{end} из {total} · {count} похожих</b>\n{escape(title)}'
        if view.mark:
            heading += f'\n{LABELS[view.mark.quadrant]}'
        lines = []
        for card in view.cards:
            action = 'поручить' if assignee else 'ответить'
            if not assignee and service._reply_is_draft(card.mail, card.response.cc):
                action = 'сохранить черновик'
            lines.append(line_for(card.mail, action))
        batch_pages = pages(lines, heading=heading)
        page = min(page, len(batch_pages) - 1)
        text = batch_pages[page]
        if not assignee:
            example = escape(compact_text(first.response.text, 260), quote=False)
            text += f'\nПример ответа\n<blockquote expandable>{example}</blockquote>'
        if len(batch_pages) > 1:
            nav = []
            if page:
                nav.append(_flow_button(service, '←', 'batchpage', f'{generation}.{page - 1}'))
            if page + 1 < len(batch_pages):
                nav.append(_flow_button(service, f'{page + 2}/{len(batch_pages)} →',
                                        'batchpage', f'{generation}.{page + 1}'))
            buttons.append(nav)
        buttons.extend([[_flow_button(service, 'Утвердить все', 'approve', generation),
                         _flow_button(service, 'Разобрать по одному', 'single', generation)]])
    else:
        heading = f'{position} · {LABELS[view.mark.quadrant]}' if view.mark else position
        text, markup = _card_markup(service, view.cards[0], heading=heading, **kwargs)
        buttons.extend(markup.inline_keyboard if markup else ())
    if (view.cards or view.question) and not kwargs.get('mode'):
        buttons.append([_flow_button(service, 'Пропустить', 'skip', generation),
                        _flow_button(service, 'Позже', 'later', generation)])
    if card := view.remember:
        if len(telegram_visible_text(text).encode('utf-16-le')) // 2 < 3960:
            text += '\nЗапомнить правку к письму «' + escape(compact_text(card.mail.subject, 55), quote=False) + '»?'
        data = f'{card.item}:{card.callback_revision}:{_scope(service)}'
        buttons.append([_button('Да, запомнить', f'm:yes:{data}'), _button('Нет', f'm:no:{data}')])
    return text, InlineKeyboardMarkup(buttons) if buttons else None


async def publish_mail_queue(bot: Bot, chat: Destination, service: Service, flow: MailFlow, *,
                             operation: str = '', generation: int | None = None, page: int = 0,
                             lane: int = 0, **kwargs):
    view = await asyncio.to_thread(flow.view, operation, generation, lane=lane)
    text, markup = _queue_message(service, view, page=page, **kwargs)
    message = view.state.queue
    if message is None or not await _edit_flow_message(bot, chat, message, text, markup):
        result = await _send(bot, chat, text, parse_mode=ParseMode.HTML, reply_markup=markup,
                             disable_notification=True)
        await asyncio.to_thread(flow.update, queue=result.message_id)


class TelegramUI:
    def __init__(self, settings: Settings, transcribe: Transcribe,
                 providers: tuple[ChatProvider, ...] | None = None, *, workspace: Workspace | None = None) -> None:
        self.settings = settings
        self.transcribe = transcribe
        self.providers = chat_providers(settings.env()) if providers is None else providers
        self.workspace = workspace
        self.private_mail_lock = asyncio.Lock()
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
        message, chat = update.effective_message, update.effective_chat
        if message and message.text.split(maxsplit=1)[0].split('@')[0].lower() == '/id':
            if chat and chat.type == ChatType.PRIVATE:
                await _text(context.bot, chat.id, f'Ваш личный ID Telegram · {chat.id}')
            return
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
            if service.settings.demo and getattr(self, 'dayplan', None) and self.workspace:
                await self.dayplan.publish(context.bot, fresh=True)
            else:
                await send_plan(context.bot, chat, service, workspace=workspace)
        elif command == '/ask':
            if arguments:
                await self._ask(context.bot, chat, service, arguments[0])
            else:
                await _text(context.bot, chat, 'Напишите вопрос после /ask. Например, /ask что у меня срочного сегодня?')
        elif command == '/reset':
            await asyncio.to_thread(service.reset_chat)
            context.chat_data.pop(self.state_key(update, 'mail_input'), None)
            await _text(context.bot, chat, 'История диалога и неподтверждённые предложения очищены.')
        elif command == '/reset_mail_demo':
            if not service.settings.demo or not service.settings.mail_matrix or workspace is None:
                await _text(context.bot, chat, 'Сброс доступен в демо-группе с темой «Почта».')
                return
            chat = workspace.destination(Event.MAIL_APPROVAL)
            flow = MailFlow(service, chat.chat_id, chat.thread_id)
            async with workspace.guard_mail():
                await asyncio.to_thread(service.reset_demo_mail)
                state = await asyncio.to_thread(flow.state)
                context.chat_data.pop(self.state_key(update, 'mail_input', target=chat), None)
                await asyncio.to_thread(flow.update, digest='', section='', page=0, active=(), lane=0,
                                        position=1, singles=(), generation=state.generation + 1)
                # Demo reset: drop the old board and queue card so a fresh board appears at the bottom.
                for old in (state.summary, state.queue):
                    if old:
                        try:
                            await context.bot.delete_message(chat.chat_id, old)
                        except TelegramError:
                            logging.warning('Не удалось удалить старое табло почты %s', old)
                await asyncio.to_thread(flow.update, summary=None, pinned=False, queue=None, digest='')
                with suppress(TelegramError):
                    await context.bot.delete_message(update.effective_message.chat_id,
                                                     update.effective_message.message_id)
                await publish_mail_flow(context.bot, chat, service, alerts=False)
        elif command in ('/metrics', '/hours'):
            await send_hours(context.bot, self.target(update, Event.CONVERSATION), service, legacy=command == '/metrics')
        elif command == '/tasks':
            await send_assignment_board(context.bot, self.target(update, Event.ASSIGNMENT_PENDING), service)
        elif command == '/protect':
            await send_protection(context.bot, self.target(update, Event.DAY_PLAN_UPDATED), service, service.today())
        elif command == '/brief':
            if not arguments:
                await _text(context.bot, chat, 'Напишите имя, ID или email сотрудника после /brief.')
            else:
                await send_briefing(context.bot, self.target(update, Event.DAY_PLAN_UPDATED), service, arguments[0])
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
                              reply_markup=None)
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
            if kind == 'h':
                await send_hours(context.bot, self.target(update, Event.CONVERSATION), service)
                return
            if kind == 'k':
                week = date.fromisoformat(key)
                if operation == 'show':
                    await send_protection(context.bot, chat, service, week)
                else:
                    count = await asyncio.to_thread(service.reserve_protection, week, version[0])
                    status = f'Защищённые блоки добавлены в календарь · {count}.' if count else 'Блоки уже добавлены.'
                    try:
                        await asyncio.to_thread(service.flush_calendar)
                    except CalendarError:
                        status = 'Блоки сохранены в очереди календаря, запись повторится автоматически.'
                    await _text(context.bot, chat, status)
                return
            if kind == 'b':
                selector = next((item for item in service.profile.calendar_protection.employees
                                 if hashlib.sha256(item.encode()).hexdigest()[:12] == key), None)
                if selector:
                    await send_briefing(context.bot, chat, service, selector)
                return
            if kind == 'j':
                if operation == 'page':
                    await send_assignment_board(context.bot, chat, service, int(key))
                elif operation == 'move':
                    await self._prompt(update, context.bot, chat, context,
                                       ('extend', key, 0, scope), 'Введите новый срок в формате ГГГГ-ММ-ДД.')
                else:
                    if operation == 'close':
                        result = await asyncio.to_thread(service.close_assignment, key)
                    else:
                        result = await asyncio.to_thread(service.act_on_overdue, key, 'remind', active=True)
                    await _text(context.bot, chat, result)
                    if operation == 'close':
                        await send_assignment_board(context.bot, chat, service)
                return
            if kind in ('l', 'm') and self._mail_flow(chat, service):
                lock = self.workspace.guard_mail() if isinstance(chat, Destination) else self.private_mail_lock
                async with lock:
                    if kind == 'l':
                        await self._flow_callback(update, context, service, chat, operation, key)
                    else:
                        await self._mail_callback(update, context, service, int(key), operation, version)
                return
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
            elif kind == 'm':
                await self._mail_callback(update, context, service, item, operation, version)
            elif operation == 'edit':
                await self._prompt(update, context.bot, chat, context, ('protocol', item, int(version[0]), scope),
                                   'Отправьте исправленный протокол или замену «было => стало». '
                                   'Голосом скажите «Было … Стало …».')
            else:
                result = await asyncio.to_thread(service.approve_protocol, item, int(version[0]))
                await asyncio.to_thread(service.flush_demo_mail)
                markup = None
                if result.startswith('Протокол утверждён. Для отправки поручений'):
                    button = meeting_assignment_telegram.protocol_button(item, int(version[0]), scope)
                    quick = meeting_assignment_telegram.quick_button(item, int(version[0]), scope)
                    markup = InlineKeyboardMarkup([[quick], [button]])
                await query.edit_message_reply_markup(reply_markup=markup)
                await _text(context.bot, chat, result)
        except ValueError as exc:
            if kind in ('l', 'm') and self._mail_flow(chat, service):
                await query.answer(str(exc), show_alert=True)
            else:
                await _text(context.bot, chat, str(exc))

    def _mail_flow(self, chat: Target, service: Service) -> MailFlow | None:
        if self.workspace and isinstance(chat, Destination) and chat == self.workspace.destination(Event.MAIL_APPROVAL):
            return MailFlow(service, chat.chat_id, chat.thread_id)
        if isinstance(chat, int) and service.settings.mail_matrix:
            return MailFlow(service, chat, 0)
        return None

    async def _flow_callback(self, update: Update, context: Context, service: Service, chat: Target,
                             operation: str, key: str) -> None:
        flow = self._mail_flow(chat, service)
        if flow is None:
            return
        target = chat if isinstance(chat, Destination) else Destination(chat, 0)
        state = await asyncio.to_thread(flow.state)
        message = update.effective_message.message_id
        if operation in ('show', 'hide', 'page', 'review'):
            if message != state.summary:
                return
            if operation == 'review':
                await asyncio.to_thread(service.review_autopilot, key)
                await asyncio.to_thread(service.mark_telegram_sent, f'reviewed:{key}')
            elif operation == 'page' and state.section:
                await asyncio.to_thread(flow.update, page=int(key))
            else:
                sections = (*MATRIX_SECTIONS, 'autopilot') if service.settings.mail_matrix else SECTION
                section = key if operation == 'show' and key in sections else ''
                await asyncio.to_thread(flow.update, section=section, page=0)
        elif operation == 'open' or message == state.queue:
            context.chat_data.pop(self.state_key(update, 'mail_input'), None)
            generation, page = None, 0
            lane = 0
            if operation == 'class' and service.settings.mail_matrix:
                generation, item, quadrant = map(int, key.split('.'))
                await asyncio.to_thread(flow.resolve_question, item, Quadrant(quadrant), generation)
                operation, generation = '', None
            elif operation == 'batchpage':
                generation, page = map(int, key.split('.'))
                operation = ''
            elif operation == 'open':
                lane = int(key) if key in ('1', '2', str(QUESTIONS)) else 0
            else:
                generation = int(key)
            await publish_mail_queue(context.bot, target, service, flow,
                                     operation=operation, generation=generation, page=page, lane=lane)
            if operation == 'approve':
                await asyncio.to_thread(service.flush_demo_mail)
        await publish_mail_flow(context.bot, target, service, alerts=False)

    def mail_input(self, update: Update, context: Context, service: Service) -> MailInput | None:
        entry = context.chat_data.get(self.state_key(update, 'mail_input'))
        if entry is None or entry.scope != _scope(service):
            return None
        reply = update.effective_message.reply_to_message
        chat = self.target(update)
        if reply and reply.message_id != entry.message and (
            not isinstance(chat, Destination) or reply.message_id != chat.thread_id
        ):
            return None
        return entry

    def _mail_choices(self, service: Service, card: MailCard):
        organization = service.organization()
        route = service.profile.routes.get(category_key(card.mail.category), '')
        suggested = card.decision.assignee or organization.resolve(route)
        return assignee_choices(card, organization, service.profile.id, suggested.id if suggested else '')

    async def _paint_mail(self, bot: Bot, chat: Target, message: int, service: Service, card: MailCard,
                          **kwargs) -> None:
        flow = self._mail_flow(chat, service)
        if flow is not None and (await asyncio.to_thread(flow.state)).queue == message:
            target = chat if isinstance(chat, Destination) else Destination(chat, 0)
            if card.response.finished and service.settings.managed_mail:
                await asyncio.to_thread(service._process_managed_mail)
            await publish_mail_queue(bot, target, service, flow, **kwargs)
            await publish_mail_flow(bot, target, service, alerts=False)
            return
        text, markup = _card_markup(service, card, **kwargs)
        chat_id = chat.chat_id if isinstance(chat, Destination) else chat
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=message, text=text, parse_mode=ParseMode.HTML,
                                        reply_markup=markup, disable_web_page_preview=True)
        except BadRequest as exc:
            if 'message is not modified' not in str(exc).casefold():
                raise

    async def _mail_callback(self, update: Update, context: Context, service: Service, item: int,
                             operation: str, version: list[str]) -> None:
        chat = self.target(update)
        message = update.effective_message.message_id
        state = self.state_key(update, 'mail_input')
        flow = self._mail_flow(chat, service)
        if flow is not None:
            queue = await asyncio.to_thread(flow.state)
            if queue.queue == message and operation not in ('yes', 'no', 'fullreply') and (
                len(queue.active) != 1 or queue.active[0][0] != item
            ):
                return
        card = await asyncio.to_thread(service.mail_card, item)
        revision = card.response.revision

        async def paint(*, mode='', hint='', choices=()):
            await self._paint_mail(context.bot, chat, message, service, card, mode=mode, hint=hint, choices=choices)

        if (version and version[0] != card.callback_revision) or (not version and operation in ('approve', 'reject')):
            await paint()
            return
        if operation in ('fullmail', 'fullreply'):
            source = card.mail.body if operation == 'fullmail' else card.response.text
            filename = 'Письмо.txt' if operation == 'fullmail' else 'Ответ.txt'
            chat_id = chat.chat_id if isinstance(chat, Destination) else chat
            thread = {'message_thread_id': chat.thread_id} if isinstance(chat, Destination) else {}
            await context.bot.send_document(chat_id=chat_id, document=InputFile(source.encode(), filename), **thread)
            return

        entry = context.chat_data.get(state)
        if entry and entry.scope == _scope(service) and entry.message == message:
            context.chat_data.pop(state, None)
        if card.response.finished:
            if operation in ('yes', 'no'):
                card = await asyncio.to_thread(service.remember_mail_card, item, revision, operation == 'yes')
            await paint()
            return
        if operation in ('edit', 'ready', 'other'):
            if entry and entry.scope == _scope(service) and entry.message != message:
                with suppress(TelegramError, ValueError):
                    prior = await asyncio.to_thread(service.mail_card, entry.item)
                    await self._paint_mail(context.bot, chat, entry.message, service, prior)
            hint = {'ready': 'Пришли готовый текст. Возьму его целиком.',
                    'other': 'Напиши или скажи полное имя сотрудника из оргструктуры.'}.get(operation, '')
            await paint(mode=operation, hint=hint)
            context.chat_data[state] = MailInput(item, revision, message, operation, _scope(service))
        elif operation == 'delegate':
            await paint(mode='delegate', choices=self._mail_choices(service, card))
        elif operation == 'pick':
            choices = self._mail_choices(service, card)
            person = next((p for p in choices if assignee_token(p) == version[1]), None)
            if person is not None:
                card = await asyncio.to_thread(service.delegate_mail_card, item, revision, person.id)
            await paint()
        elif operation in ('approve', 'reject'):
            card = await asyncio.to_thread(service.finish_mail_card, item, revision, skip=operation == 'reject')
            if operation == 'approve':
                await asyncio.to_thread(service.flush_demo_mail)
            await paint()
            if operation == 'approve' and not card.response.draft and card.response.finished:
                await self._demo_followup(context.bot, chat, service, card)
                if service.demo_mail_enabled():
                    asyncio.create_task(self._demo_seen(service, card.mail.subject))
        else:
            await paint()

    async def _demo_seen(self, service: Service, subject: str) -> None:
        # Отвеченное письмо и копия ответа (приходит через несколько секунд) — прочитанные в ящике Ивана.
        from .demo_seen import mark_answered_seen

        for delay in (2, 10, 25):
            await asyncio.sleep(delay)
            try:
                await asyncio.to_thread(mark_answered_seen, service.settings.env(), subject)
            except (OSError, imaplib.IMAP4.error) as exc:
                LOG.warning('demo seen failed: %s', exc)

    async def _demo_followup(self, bot: Bot, chat: Target, service: Service, card: MailCard) -> None:
        # Обещание из ответа клиенту («я ему сейчас напишу») агент выполняет сам, сразу после «Отправить».
        from .proactive import demo_followup

        followup = demo_followup(card.mail.id)
        person = service.organization().resolve(followup['name']) if followup else None
        if person is None or card.response.assignee:
            return
        configured = {owner: chat_id for chat_id, owner in self.settings.chats().items()}
        telegram_chat = configured.get(person.id)
        if telegram_chat is None:
            try:
                with service.database() as db:
                    row = db.execute('SELECT telegram_chat_id FROM voice_people WHERE person=?', (person.id,)).fetchone()
                telegram_chat = row[0] if row else None
            except sqlite3.Error:
                telegram_chat = None
        text = f'{followup["text"]}\n\nИван Петров'
        try:
            if telegram_chat is not None:
                await _send(bot, telegram_chat, text, parse_mode=None)
                where = 'в личку'
            elif self.workspace and self.workspace.team is not None:
                await _send(bot, self.workspace.team, f'Кому · {person.name}\n{text}', parse_mode=None)
                where = 'в «Команду»'
            else:
                return
        except TelegramError as exc:
            LOG.warning('demo followup failed: %s', exc)
            await _text(bot, chat, f'Письмо ушло, а {followup["short"]} в Телеграм написать не вышло: {exc}')
            return
        LOG.info('demo followup sent %s %s', person.id, where)
        await demo_dayplan.post_control(self, bot, service, person.name, followup['short'], followup['text'])

    async def _edit_mail(self, update: Update, context: Context, service: Service,
                         entry: MailInput, text: str) -> None:
        chat = self.target(update)
        key = self.state_key(update, 'mail_input')
        card = await asyncio.to_thread(service.mail_card, entry.item)
        if card.response.finished or card.response.revision != entry.revision:
            context.chat_data.pop(key, None)
            await self._paint_mail(context.bot, chat, entry.message, service, card)
            return
        try:
            if entry.mode == 'other':
                card = await asyncio.to_thread(service.delegate_mail_card, entry.item, entry.revision, text.strip())
            else:
                with track(service, 'mail', mail_decision_id(card.mail)):
                    revised, add, remove = await asyncio.to_thread(
                        rewrite_response, card.mail, card.response, text, self.providers,
                        today=service.today(), verbatim=entry.mode == 'ready',
                    )
                note = 'готовый текст' if revised == text else text
                card = await asyncio.to_thread(
                    service.revise_mail_card, entry.item, entry.revision, revised, note, add, remove,
                )
        except ProviderError:
            await self._paint_mail(context.bot, chat, entry.message, service, card, mode='ready', hint=REWRITE_FAILED)
            context.chat_data[key] = replace(entry, mode='ready')
            return
        except ValueError as exc:
            latest = await asyncio.to_thread(service.mail_card, entry.item)
            if latest.response.revision != entry.revision or latest.response.finished:
                await self._paint_mail(context.bot, chat, entry.message, service, latest)
                context.chat_data.pop(key, None)
            else:
                await self._paint_mail(context.bot, chat, entry.message, service, card,
                                       mode=entry.mode, hint=compact_text(str(exc), 185))
            return
        await self._paint_mail(context.bot, chat, entry.message, service, card)
        context.chat_data.pop(key, None)

    async def edit(self, update: Update, context: Context) -> None:
        service = await self.service(update)
        message = update.effective_message
        if service is None or message is None:
            return
        mail_input = self.mail_input(update, context, service)
        edit_key = self.state_key(update, 'edit')
        intent = context.chat_data.get(edit_key)
        if intent and intent[3] != _scope(service):
            context.chat_data.pop(edit_key, None)
            intent = None
        if not mail_input and intent and message.reply_to_message and message.reply_to_message.message_id != intent[4]:
            return
        chat = self.target(update)
        try:
            if message.voice:
                if (message.voice.file_size or 0) > 20_000_000:
                    raise ValueError('Голосовое сообщение слишком большое. Отправьте короткую запись.')
                audio = await message.voice.get_file()
                text = await self.transcribe(bytes(await audio.download_as_bytearray()))
            else:
                text = message.text
            if mail_input:
                flow = self._mail_flow(chat, service)
                if flow is None:
                    await self._edit_mail(update, context, service, mail_input, text)
                else:
                    lock = self.workspace.guard_mail() if isinstance(chat, Destination) else self.private_mail_lock
                    async with lock:
                        state = await asyncio.to_thread(flow.state)
                        if state.queue != mail_input.message or state.active == ((mail_input.item, mail_input.revision),):
                            await self._edit_mail(update, context, service, mail_input, text)
                        else:
                            context.chat_data.pop(self.state_key(update, 'mail_input'), None)
                return
            text = text.strip()
            if intent is None:
                await self._ask(context.bot, chat, service, text)
                return
            kind, item, version, _, _ = intent
            if kind == 'protocol':
                draft, rule = await asyncio.to_thread(service.edit_protocol, item, version, text)
                await _text(context.bot, chat, f'Запомнил правило для следующих протоколов.\n{rule}')
                await send_draft(context.bot, chat, service, draft)
            elif kind == 'extend':
                result = await asyncio.to_thread(service.act_on_overdue, item, 'move', text, active=True)
                await _text(context.bot, chat, result)
                await send_assignment_board(context.bot, chat, service)
            elif kind == 'overdue':
                result = await asyncio.to_thread(service.act_on_overdue, item, 'move', text)
                with suppress(TelegramError):
                    await context.bot.edit_message_reply_markup(
                        chat_id=update.effective_chat.id, message_id=version, reply_markup=None)
                await _text(context.bot, chat, result)
            context.chat_data.pop(edit_key, None)
        except ValueError as exc:
            if mail_input:
                card = await asyncio.to_thread(service.mail_card, mail_input.item)
                await self._paint_mail(context.bot, chat, mail_input.message, service, card,
                                       mode=mail_input.mode, hint=compact_text(str(exc), 185))
            else:
                await _text(context.bot, chat, str(exc))


async def send_autonomy_report(bot: Bot, chat: Target, service: Service, decision_id: str, report: str, *,
                               closed: bool = False) -> None:
    button = _button('Вернуть на проверку', f'x:review:{decision_id}:{_scope(service)}')
    await _text(bot, chat, f'Автопилот\n{report}', markup=None if closed else InlineKeyboardMarkup([[button]]))


async def send_pending_mail(bot: Bot, chat: Target, service: Service) -> None:
    for decision_id, report in await asyncio.to_thread(service.pending_autonomy_reports):
        await send_autonomy_report(bot, chat, service, decision_id, report)
        await asyncio.to_thread(service.acknowledge_autonomy_report, decision_id)
    for item, *_ in await asyncio.to_thread(service.telegram_mail_actions):
        try:
            card = await asyncio.to_thread(service.mail_card, item)
        except ValueError:
            continue
        if not card.response.finished:
            await send_mail_card(bot, chat, service, card)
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
                               closed: bool = False, recipient: str = ''):
    markup = None
    if not closed and notice.kind in ('reminder', 'escalation'):
        key = f'{notice.id}:{_scope(service)}'
        markup = InlineKeyboardMarkup([[_button('Остановить контроль ответа', f'f:close:{key}')]])
    text = f'Кому · {recipient}\n{notice.text}' if recipient else notice.text
    if notice.kind == 'escalation':
        text = f'⚠️ Эскалация\n{text}'
    return await _text(bot, chat, text, markup=markup)


async def send_task_notices(bot: Bot, chat: Target, service: Service, *, owner: int,
                            workspace: Workspace | None = None) -> None:
    for key, text, kind, task in await asyncio.to_thread(service.telegram_assignment_notices):
        await send_assignment_notice(bot, chat, service, text, kind, task)
        await asyncio.to_thread(service.mark_telegram_sent, key)
    for notice in await asyncio.to_thread(service.tick_followup):
        if await meeting_assignment_telegram.send_notice(bot, owner, service, notice, workspace=workspace):
            continue
        await send_followup_notice(bot, chat, service, notice)
        await asyncio.to_thread(service.acknowledge_followup, notice.id)


async def send_hours(bot: Bot, chat: Target, service: Service, today: date | None = None,
                     *, legacy: bool = False) -> None:
    metrics = await asyncio.to_thread(service.metrics, today)
    await _send(bot, chat, metrics_text(metrics, telegram=True, legacy=legacy), parse_mode=ParseMode.HTML)


async def send_briefing(bot: Bot, chat: Target, service: Service, selector: str) -> None:
    brief = await asyncio.to_thread(service.employee_briefing, selector)
    await _text(bot, chat, briefing_text(brief))


def weekly_due(profile: Profile, now: datetime) -> tuple[str, date] | None:
    days = ('пон', 'вто', 'сре', 'чет', 'пят', 'суб', 'вос')
    rhythm = profile.rhythm.get('weekly', 'Пятница, 17:00').casefold()
    day = next((index for index, prefix in enumerate(days) if rhythm.startswith(prefix)), 4)
    match = re.search(r'\b(\d{1,2}):(\d{2})\b', rhythm)
    try:
        at = time(int(match[1]), int(match[2])) if match else time(17)
    except ValueError:
        at = time(17)
    monday = now.date() - timedelta(days=now.weekday())
    due = monday + timedelta(days=day)
    if now < datetime.combine(due, at, profile.timezone):
        return None
    return f'weekly:{monday}', now.date()


async def tick_chat(bot: Bot, settings: Settings, chat: int, profile: str,
                    now: datetime | None = None, *, workspace: Workspace | None = None,
                    transport: MailTransport | None = None, meetings: bool = True,
                    private_mail_lock: asyncio.Lock | None = None) -> None:
    service = await asyncio.to_thread(Service, settings, profile, **({'clock': lambda: now} if now else {}))
    operations = _tick_operations(bot, service, chat, now, workspace=workspace, transport=transport,
                                  private_mail_lock=private_mail_lock)
    if meetings:
        await asyncio.gather(operations, _publish_meetings(bot, service, chat, workspace))
    else:
        await operations


async def _publish_meetings(bot: Bot, service: Service, chat: int, workspace: Workspace | None) -> None:
    target = workspace.destination(Event.PROTOCOL_APPROVAL) if workspace else chat
    async with process_lock(service.directory / '.meeting-publication.lock'):
        if service.settings.meeting_output:
            await asyncio.to_thread(service.import_meeting_outbox, service.settings.meeting_output)
        for draft in await asyncio.to_thread(service.drafts, unannounced=True):
            await send_draft(bot, target, service, draft)
            await asyncio.to_thread(service.mark_announced, draft.id)
    if service.settings.managed_mail or workspace:
        for key, text in await asyncio.to_thread(service.meeting_updates):
            markup = InlineKeyboardMarkup([[_button('Рассмотрено', f'q:ack:{key}:{_scope(service)}')]])
            await _text(bot, target, text, markup=markup)
            await asyncio.to_thread(service.mark_telegram_sent, key)


async def _tick_operations(bot: Bot, service: Service, chat: int, now: datetime | None, *,
                           workspace: Workspace | None, transport: MailTransport | None,
                           private_mail_lock: asyncio.Lock | None) -> None:
    settings = service.settings
    def destination(event: Event) -> Target:
        return workspace.destination(event) if workspace else chat

    instant = now or service.clock()
    use_imap = (settings.mail_source == 'imap' and not settings.demo and service.profile.id == settings.dataset_profile)
    if use_imap:
        try:
            await asyncio.to_thread(service.ingest)
        except MailboxError as exc:
            LOG.warning('Обновление входящих: %s', exc)
    local = instant.astimezone(service.profile.timezone)
    sent_plan = False
    if (workspace or not settings.demo or now is not None) and local.time() >= service.profile.morning_at:
        if not await asyncio.to_thread(service.morning_sent, local.date()):
            await asyncio.to_thread(service.remind, local.date())
            try:
                await send_plan(bot, chat, service, workspace=workspace, cards=not settings.managed_mail)
            except CalendarError as exc:
                LOG.warning('Обновление плана: %s', exc)
            else:
                await asyncio.to_thread(service.morning_sent, local.date(), mark=True)
                sent_plan = True
    if (not settings.demo or now is not None) and not use_imap:
        await asyncio.to_thread(service.ingest)
    if workspace and not sent_plan and (settings.demo or local.time() >= service.profile.morning_at):
        try:
            await send_plan(bot, chat, service, workspace=workspace)
        except CalendarError as exc:
            LOG.warning('Обновление плана: %s', exc)
    if workspace and settings.managed_mail:
        async with workspace.guard_mail():
            await publish_mail_flow(bot, workspace.destination(Event.MAIL_APPROVAL), service)
    elif settings.managed_mail and settings.mail_matrix:
        async with private_mail_lock or asyncio.Lock():
            await publish_mail_flow(bot, Destination(chat, 0), service)
    elif settings.managed_mail:
        await send_pending_mail(bot, chat, service)
    await meeting_assignment_telegram.drain(bot, service, workspace=workspace)
    if settings.managed_mail or workspace:
        await asyncio.to_thread(service.remind, local.date())
        await send_task_notices(bot, destination(Event.ASSIGNMENT_PENDING), service, owner=chat, workspace=workspace)
    try:
        for key, selector in await asyncio.to_thread(service.due_briefings):
            await send_briefing(bot, destination(Event.DAY_PLAN_UPDATED), service, selector)
            await asyncio.to_thread(service.mark_telegram_sent, key)
    except CalendarError as exc:
        LOG.warning('Подготовка сводки 1:1: %s', exc)
    weekly = weekly_due(service.profile, local)
    if weekly and not await asyncio.to_thread(service.telegram_sent, weekly[0]):
        await send_hours(bot, destination(Event.CONVERSATION), service, weekly[1])
        await asyncio.to_thread(service.mark_telegram_sent, weekly[0])
    if use_imap:
        transport = await asyncio.to_thread(service.mail_transport)
    try:
        await asyncio.to_thread(service.flush_calendar)
    except CalendarError as exc:
        LOG.warning('Запись в календарь: %s', exc)
    if transport is not None and service.profile.id == settings.dataset_profile:
        await asyncio.to_thread(service.flush_mail, transport)


async def _schedule(application: Application, settings: Settings, workspace: Workspace | None,
                    transport: MailTransport | None, private_mail_lock: asyncio.Lock | None = None) -> None:
    async def mail_tick(chat: int, profile: str, group: Workspace | None) -> None:
        await tick_chat(application.bot, settings, chat, profile, workspace=group, transport=transport, meetings=False,
                        private_mail_lock=private_mail_lock)

    async def meeting_tick(chat: int, profile: str, group: Workspace | None) -> None:
        service = await asyncio.to_thread(Service, settings, profile)
        await _publish_meetings(application.bot, service, chat, group)

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(_repeat_tick(settings, workspace, mail_tick, interval=15))
        tasks.create_task(_repeat_tick(settings, workspace, meeting_tick, interval=3))


async def _repeat_tick(settings: Settings, workspace: Workspace | None, tick, *, interval: float) -> None:
    while True:
        try:
            jobs = await asyncio.gather(*(
                tick(chat, profile, workspace if chat == settings.topic_owner else None)
                for chat, profile in settings.chats().items()
            ), return_exceptions=True)
            for result in jobs:
                if isinstance(result, Exception):
                    LOG.warning('Ошибка планировщика: %s', type(result).__name__)
        except ValueError as exc:
            LOG.warning('%s', exc)
        await asyncio.sleep(interval)


def build_application(settings: Settings, transcribe: Transcribe | None = None, *,
                      request: BaseRequest | None = None, polling: bool = True,
                      workspace: Workspace | None = None) -> Application:
    from .agent import register_handlers

    settings = replace(settings, managed_mail=True)
    config = settings.env()
    token = settings.dotenv().get('TELEGRAM_BOT_TOKEN')
    if not token or not settings.chats():
        raise ValueError('Заполните TELEGRAM_BOT_TOKEN и TELEGRAM_CHATS в .env.')
    if workspace is None and settings.topics and settings.topics.is_file():
        workspace = Workspace.load(settings.topics)
    if workspace and settings.topic_owner not in settings.chats():
        raise ValueError('В TELEGRAM_CHATS нет владельца группы с темами.')
    ui = TelegramUI(settings, transcribe or Deepgram(config.get('DEEPGRAM_API_KEY') or '', fallback=config.get('DEEPGRAM_API_KEY_2') or ''), workspace=workspace)
    transport = MailTransport.from_config(config, demo=settings.demo) if settings.mail_source == 'csv' else None

    async def start(application: Application) -> None:
        if workspace:
            try:
                await workspace.ensure_team(application.bot)
            except (TelegramError, OSError, ValueError, KeyError) as exc:
                LOG.warning('Не удалось подготовить тему «Команда»: %s', type(exc).__name__)
        application.bot_data['scheduler'] = asyncio.create_task(
            _schedule(application, settings, workspace, transport, ui.private_mail_lock),
        )

    async def stop(application: Application) -> None:
        task = application.bot_data.pop('scheduler', None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def report_error(update: object, context: Context) -> None:
        LOG.error('Ошибка Telegram: %s: %s', type(context.error).__name__, context.error, exc_info=context.error)
        if isinstance(update, Update) and (location := ui.location(update)) is not None:
            with suppress(TelegramError, OSError):
                await _text(context.bot, location[0], 'Действие прервалось. Повторите попытку.')

    builder = Application.builder().token(token)
    if os.environ.get('ASSISTANT_LONG_TIMEOUTS') == '1':
        builder = (builder.request(HTTPXRequest(connect_timeout=20, read_timeout=40, write_timeout=40, pool_timeout=30))
                   .get_updates_request(HTTPXRequest(connect_timeout=20, read_timeout=60, write_timeout=40, pool_timeout=30)))
    if request is not None:
        builder.request(request)
    if not polling:
        builder.updater(None)
    app = (builder.defaults(Defaults(parse_mode=ParseMode.HTML))
           .post_init(start).post_stop(stop).post_shutdown(stop).build())
    app.add_handler(CommandHandler(['start', 'plan', 'metrics', 'hours', 'tasks', 'protect', 'brief', 'protocol',
                                    'profile', 'ask', 'reset', 'reset_mail_demo', 'id'], ui.command))
    app.add_handler(CallbackQueryHandler(
        ui.callback, pattern=r'^(?:m:(?:approve|reject|delegate|edit):\d+(?::\d+)?'
                             r'|m:(?:ready|other|back|yes|no|fullmail|fullreply):\d+:\d+'
                             r'|m:pick:\d+:\d+:[0-9a-f]{10}|p:(?:approve|edit):\d+:\d+'
                             r'|a:confirm:\d+|(?:s:reply|r:remind):[0-9a-f]{24}'
                             r'|d:expand:\d{4}-\d{2}-\d{2}|t:close:a-[0-9a-f]{16}|f:close:\d+'
                             r'|o:(?:remind|move|take):a-[0-9a-f]{16}'
                             r'|j:(?:remind|move|close):a-[0-9a-f]{16}|j:page:\d+'
                             r'|h:hours:0|b:brief:[0-9a-f]{12}'
                             r'|k:show:\d{4}-\d{2}-\d{2}|k:add:\d{4}-\d{2}-\d{2}:[0-9a-f]{12}'
                             r'|(?:q:ack|x:review):[0-9a-f]{24}'
                             r'|l:(?:open|hide|page|skip|later|approve|single):\d+'
                             r'|l:batchpage:\d+\.\d+|l:class:\d+\.\d+\.[1-4]'
                             r'|l:show:[a-z]+|l:review:[0-9a-f]{24}):[0-9a-f]{10}$'))
    app.add_handler(MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.VOICE, ui.edit))
    app.add_error_handler(report_error)
    meeting_assignment_telegram.register_handlers(app, ui)
    ui.dayplan = demo_dayplan.register_handlers(app, ui)
    register_handlers(app, ui)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description='Telegram-бот руководителя')
    parser.add_argument('--demo', action='store_true', help='Использовать отдельное состояние демо')
    parser.add_argument('--env-file', type=Path, default=Path('.env'))
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    try:
        app = build_application(Settings.load(args.env_file, demo=args.demo))
    except ValueError as exc:
        parser.error(str(exc))
    app.run_polling(allowed_updates=['message', 'callback_query'])


if __name__ == '__main__':
    main()
