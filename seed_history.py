"""Показать в Telegram демо-историю за вчера и сегодня."""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import sqlite3
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from telegram.request import HTTPXRequest
from telegram import Bot
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

from assistant.autonomy import DecisionKey, Feedback, MailDecision, allowed, mail_decision_id
from assistant.bot import (
    _scope, _send, _text, publish_mail_flow, send_assignment_notice, send_draft,
    send_followup_notice, send_plan, send_welcome,
)
from assistant.chat import format_telegram_answer
from assistant.delivery import ADDRESS
from assistant.mail_flow import MailFlow, SECTION
from assistant.mail_groups import mail_key
from assistant.mail_matrix import Quadrant
from assistant.models import Email
from assistant.morning import WEEKDAYS, day_label, telegram_visible_text
from assistant.profile_store import atomic_write
from assistant.protocols import parse_protocol
from assistant.service import Service
from assistant.settings import Settings
from assistant.topics import Event, Workspace

HISTORY = ('m002', 'm003', 'm005', 'm007', 'm008', 'm012')
APPROVALS = ('m018', 'm023', 'm026', 'm027')
LIVE = (*APPROVALS, 'm020', 'm025')
SOURCE = 'seed-history'
HISTORY_MEETING = 'Статус e-commerce'
LIVE_MEETING = 'Комитет коммерческого директора'
CRM_SUMMARY = 'Интеграция CRM, обработка заказов и единая картина клиента-Summary.txt'
HISTORY_PROTOCOL = f'telegram/{SOURCE}.txt'
REPORT_TEMPLATE = DecisionKey('reply', 'seed-ack-report')


class Journal:
    def __init__(self, path: Path, scope: str, day: date) -> None:
        self.path = path
        self.data = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {
            'scope': scope, 'day': day.isoformat(), 'messages': {}, 'completed': False,
        }
        if self.data['scope'] != scope:
            raise ValueError('Журнал seed_history относится к другому demo-прогону.')
        if self.data['day'] != day.isoformat():
            raise ValueError('Для истории на новую дату нужен новый каталог демо-состояния.')
        if not self.data.get('mail_flow'):
            self.data.update(mail_flow=True, completed=False)

    def save(self) -> None:
        atomic_write(self.path, json.dumps(self.data, ensure_ascii=False, indent=2).encode())

    def delivered(self, key: str) -> bool:
        return self.data['messages'].get(f'{key}:1') is not None


class Publication:
    """Journal individual Telegram messages, including continuation pages."""

    def __init__(self, bot, journal: Journal, key: str, *, history: date | None = None) -> None:
        self.bot, self.journal, self.key, self.history = bot, journal, key, history
        self.page = 0
        self.edit_message_text = bot.edit_message_text
        self.pin_chat_message = bot.pin_chat_message

    async def send_message(self, chat_id: int, text: str, **kwargs):
        self.page += 1
        key = f'{self.key}:{self.page}'
        messages = self.journal.data['messages']
        if key in messages:
            if messages[key] is None:
                raise ValueError(f'Не подтверждена доставка {key}. Сверьте сообщение в группе и журнал.')
            return SimpleNamespace(message_id=messages[key])
        messages[key] = None
        self.journal.save()
        try:
            prefix = f'🕘 {day_label(self.history, full=True)}\n' if self.history else ''
            result = await self.bot.send_message(chat_id=chat_id, text=prefix + text, **kwargs)
        except (BadRequest, Forbidden, RetryAfter):
            # Telegram explicitly refused the request. The normal retry path can resend it.
            self.page -= 1
            del messages[key]
            self.journal.save()
            raise
        messages[key] = result.message_id
        self.journal.save()
        return result


class ExistingPlan:
    def __init__(self, bot) -> None:
        self.edit_message_text = bot.edit_message_text
        self.pin_chat_message = bot.pin_chat_message

    async def send_message(self, **kwargs):
        raise ValueError('Закреплённый план недоступен для редактирования. Проверьте запись плана в .runtime.')


class PreviewBot:
    def __init__(self, plan_thread: int) -> None:
        self.plan_thread = plan_thread
        self.threads = {}
        self.counts = Counter()

    def show(self, method: str, thread: int, text: str, reply_markup) -> None:
        self.counts[method, thread] += 1
        print(f'\n[{method} · тема {thread}]\n{telegram_visible_text(text)}')
        if reply_markup:
            for row in reply_markup.inline_keyboard:
                print('  ' + ' | '.join(f'{button.text} [{button.callback_data}]' for button in row))

    async def send_message(self, *, chat_id: int, message_thread_id: int, text: str, reply_markup=None, **kwargs):
        self.show('sendMessage', message_thread_id, text, reply_markup)
        message_id = 1000 + self.counts.total()
        self.threads[message_id] = message_thread_id
        return SimpleNamespace(message_id=message_id)

    async def edit_message_text(self, *, chat_id: int, message_id: int, text: str, reply_markup=None, **kwargs):
        self.show('editMessageText', self.threads.get(message_id, self.plan_thread), text, reply_markup)

    async def pin_chat_message(self, **kwargs):
        self.show('pinChatMessage', self.threads.get(kwargs['message_id'], self.plan_thread), '', None)
        return True


def train(service: Service, email: Email, proposal: MailDecision, *, edit_source: Email | None = None) -> None:
    """Initialize a reproducible checkpoint of the demo's trust history."""
    with service.database() as db, db:
        db.execute('BEGIN IMMEDIATE')
        autonomy = service._autonomy(db)
        if any(trust.key == proposal.key for trust in autonomy.statuses()):
            return
        triage = service._triage(db)
        if not allowed(triage, email, proposal) or (edit_source and not allowed(triage, edit_source, proposal)):
            raise ValueError(f'Демо-правило автопилота недоступно для письма {email.id}.')
        autonomy.set_enabled(proposal.key, True)
        for index in range(service.profile.autonomy_threshold):
            autonomy.record(proposal, f'{SOURCE}:{email.id}:{index}', Feedback.CONFIRMED, eligible=True)
        if edit_source:
            autonomy.record(proposal, mail_decision_id(edit_source), Feedback.EDITED, eligible=True)


def mail_item(service: Service, email: Email) -> tuple[int, MailDecision | None]:
    with service.database() as db:
        item = service._mail_groups(db)[mail_key(email)][0]['id']
        return item, service._mail_proposal(db, item)


def check_plan(workspace: Workspace) -> None:
    if workspace.plan_path is None or not workspace.plan_path.is_file():
        raise ValueError('Файл существующего закреплённого плана не найден.')
    state = json.loads(workspace.plan_path.read_text(encoding='utf-8'))
    if (state['chat_id'], state['threads']) != (workspace.chat_id, workspace.threads) or not (
        state.get('plan_message_id') and state.get('plan_pinned')
    ):
        raise ValueError('В .runtime нет закреплённого плана этой группы.')


class Seed:
    def __init__(self, service: Service, history_settings: Settings, workspace: Workspace, bot, journal: Journal):
        self.live, self.history_settings = service, history_settings
        self.workspace, self.bot, self.journal = workspace, bot, journal
        self.timezone = service.profile.timezone
        self.today = service.today()
        self.previous_day = self.today - timedelta(days=1)
        self.tomorrow = self.today + timedelta(days=1)
        self.friday = self.today + timedelta(days=(4 - self.today.weekday()) % 7)
        self.emails = {item.id: item for item in service.inbox()}
        self.calendar = service.dataset_view().calendar(self.timezone)
        self.organization = service.organization()

    def yesterday(self, hour: int, minute: int = 0) -> Service:
        stamp = datetime.combine(self.previous_day, time(hour, minute), self.timezone)
        return Service(self.history_settings, self.live.profile.id, clock=lambda: stamp, demo_day=self.today)

    def meeting(self, title: str, day: date):
        event, = (event for event in self.calendar if event.title == title and event.start.date() == day)
        return event, tuple(address for address in event.attendees if ADDRESS.fullmatch(address))

    async def post(self, key: str, event: Event, send: Callable[..., Awaitable], *args, **kwargs) -> None:
        bot = Publication(self.bot, self.journal, key,
                          history=self.previous_day if key.startswith('yesterday/') else None)
        await send(bot, self.workspace.destination(event), *args, **kwargs)

    async def mail_history(self) -> None:
        service = self.yesterday(17)
        selected = {mail_key(self.emails[item]) for item in HISTORY}
        service.ingest(emails=[email for email in self.emails.values()
                              if email.received.date() == self.previous_day and mail_key(email) in selected])
        for source_id in HISTORY:
            email = self.emails[source_id]
            item, proposal = mail_item(service, email)
            if source_id == 'm008':
                if proposal is None:
                    raise ValueError(f'Для письма {source_id} нет шаблона ответа.')
                delegate = MailDecision(
                    DecisionKey('delegate', 'календарь', 'p08'),
                    f'Проверить свободный слот на {WEEKDAYS[self.tomorrow.weekday()]} в 11:00 '
                    'для статуса e-commerce и сверить защищённые блоки.',
                )
                train(service, email, proposal)
                train(service, email, delegate)
                report = service.execute_autonomous_mail(email, (proposal, delegate), announce=False)
                if report is None:
                    raise ValueError(f'Автопилот не выполнил {source_id}.')
            elif source_id in ('m005', 'm012', 'm002'):
                preview = service.mail_card(item)
                if source_id == 'm002' and not preview.response.assignee:
                    preview = service.delegate_mail_card(preview.item, preview.response.revision, 'sales')
                service.finish_mail_card(preview.item, preview.response.revision)
        destination = self.workspace.destination(Event.MAIL_APPROVAL)
        flow = MailFlow(service, destination.chat_id, destination.thread_id)
        summary = flow.summary(day=self.previous_day)
        lines = [f'<b>{escape(summary.heading(historical=True))}</b>']
        for name, label in SECTION.items():
            section = [line.text for line in summary.lines if line.section == name]
            if section:
                lines.append(f'{escape(label)}\n<blockquote expandable>'
                             + escape('\n'.join(section)) + '</blockquote>')
        await self.post('yesterday/mail/summary', Event.MAIL_APPROVAL, _send, '\n'.join(lines), parse_mode='HTML',
                        disable_notification=True)

    def replay_mail_results(self) -> None:
        history = self.yesterday(17)
        selected = [self.emails[item] for item in HISTORY]
        with history.database() as db:
            results = {row['source_id']: row['resolution'] for row in db.execute(
                'SELECT source_id, resolution FROM mail_items WHERE resolution IS NOT NULL')}
        self.live.ingest(emails=selected, reserve_telegram=True)
        with self.live.database() as db, db:
            db.execute('BEGIN IMMEDIATE')
            groups = self.live._mail_groups(db)
            for email in selected:
                group = groups[mail_key(email)]
                if email.id in results and not any(row['resolution'] for row in group):
                    db.executemany('UPDATE mail_items SET resolution=? WHERE id=?',
                                   ((results[email.id], row['id']) for row in group))

    def history_body(self) -> str:
        archive = self.live._protocol_archive()
        path, = archive.rglob(CRM_SUMMARY)
        source = path.read_text(encoding='utf-8-sig').splitlines()
        subjects = (
            'На основе этих заказов из 1С создавать',
            'Правила обработки писем зафиксированы',
        )
        excerpts = [next(line.split('** ', 1)[1] for line in source if subject in line) for subject in subjects]
        excerpts = [line.replace('&gt;', '>') for line in excerpts]
        actions = ('Подготовить концепцию технической реализации',
                   'Сделать грубую оценку трудозатрат по каждому блоку задач')
        sourced = [next(line for line in source if action.casefold() in line.casefold()) for action in actions]
        if not all(line.startswith('- [ ]') for line in sourced):
            raise ValueError('В исходном протоколе изменились дальнейшие шаги.')
        return (f'# {HISTORY_MEETING} · интеграция CRM и Store\n'
                f'Демо на основе протокола «{source[0]}».\n\n'
                f'## Решения\n- {excerpts[0]}\n- {excerpts[1]}\n\n'
                '## Поручения\n'
                f'- [ ] {actions[0]}; исполнитель: Анна Волкова; срок: {self.previous_day}\n'
                f'- [ ] {actions[1]}; исполнитель: Дмитрий Козлов; срок: {self.tomorrow}')

    async def meeting_history(self, body: str) -> None:
        event, recipients = self.meeting(HISTORY_MEETING, self.previous_day)
        service = self.yesterday(16)
        draft = service.stage_protocol(SOURCE, body, event.end, recipients)
        service.approve_protocol(draft.id, draft.revision)
        with service.database() as db:
            addresses, = db.execute('SELECT recipient FROM artifacts WHERE key=?', (f'protocol:{draft.id}',)).fetchone()
        labels = ', '.join(f'{self.organization.resolve(address.split("@")[0]).name} <{address}>'
                           for address in addresses.split(', '))
        await self.post('yesterday/protocol', Event.PROTOCOL_APPROVAL, send_draft,
                        service, replace(draft, status='approved'), recipients=labels)

        with service.registry() as registry:
            assignments = {item.id: item for item in registry.assignments(self.previous_day)}
            notices = registry.outbox()
        for notice in notices:
            await self.post(f'yesterday/assignment/{notice.task_id}', Event.ASSIGNMENT_DISPATCHED,
                            send_assignment_notice, service, notice.message, notice.kind, notice.task_id,
                            closed=True, recipient=notice.recipient)
            task = assignments[notice.task_id]
            person = self.organization.resolve(task.owner)
            service.start_followup(task.id, task.title, person.id, person.name, due=service.clock())

        task_ids = set(assignments)
        await self.followup_history(self.yesterday(16, 10), task_ids)
        answered = next(item for item in assignments.values() if item.owner == 'Дмитрий Козлов')
        service = self.yesterday(17)
        service.record_followup_reply(
            answered.id, 'p03', SOURCE, 'Основные блоки выделил, жду оценку интеграции 1С.',
            summary='Блоки выделены, для итоговой оценки нужна оценка интеграции 1С.',
            next_step='Получить оценку от команды 1С и сверить трудозатраты по блокам.',
        )
        await self.followup_history(service, task_ids)
        await self.followup_history(self.yesterday(18, 15), task_ids)

    async def followup_history(self, service: Service, task_ids: set[str]) -> None:
        for notice in service.tick_followup():
            if notice.task_id not in task_ids:
                continue
            event = {'reminder': Event.REMINDER, 'reply': Event.ASSIGNEE_REPLY, 'escalation': Event.ESCALATION}[notice.kind]
            await self.post(f'yesterday/followup/{notice.kind}/{notice.task_id}', event, send_followup_notice,
                            service, notice, closed=True, recipient=self.organization.resolve(notice.recipient).name)
            service.acknowledge_followup(notice.id)

    async def chat_history(self) -> None:
        forecast = self.emails['m007']
        quote = self.emails['m002']
        meeting, _ = self.meeting(HISTORY_MEETING, self.previous_day)
        turns = (
            ('Что было в прогнозе продаж на этот месяц?',
             f'По письму «{forecast.subject}».\n• {forecast.body}'),
            ('Что запросил «ТехноСтрой» и когда был статус e-commerce?',
             f'По запросу КП и календарю за {day_label(self.previous_day, full=True)}.\n• {quote.body}\n'
             f'• {meeting.title} · {meeting.start:%H:%M}–{meeting.end:%H:%M}.'),
        )
        for index, (question, answer) in enumerate(turns, 1):
            await self.post(f'yesterday/chat/{index}/question', Event.CONVERSATION, _text, f'Руководитель · {question}')
            rendered = format_telegram_answer(answer)
            await self.post(f'yesterday/chat/{index}/answer', Event.CONVERSATION, _send, rendered, parse_mode='HTML')

    async def live_mail(self) -> None:
        service = self.live
        access = self.emails['m025']
        dashboard = self.emails['m020']
        auto = MailDecision(
            DecisionKey('delegate', 'доступы', 'p08'),
            'Собрать сведения по заявке на доступ к CRM для Сергея К. Передать на согласование руководителю.',
        )
        before = MailDecision(REPORT_TEMPLATE, 'Отчёт получил, спасибо.')
        revised = replace(before, text='Отчёт получил. Уточни, пожалуйста, причины отклонения от плана.')
        selected = {mail_key(self.emails[item]) for item in LIVE}
        service.ingest(emails=[email for email in self.emails.values()
                              if email.received.date() == self.today and mail_key(email) in selected],
                       reserve_telegram=True,
                       demo_proposals={access.id: auto, dashboard.id: revised})
        if service.settings.mail_matrix:
            item, _ = mail_item(service, access)
            with service.database() as db, db:
                db.execute('BEGIN IMMEDIATE')
                mark = service._matrix_mark(db, item)
                if mark and mark.question:
                    # This demo rule hands off fact-gathering under leader review.
                    service._correct_mail_matrix(db, item, Quadrant.STRATEGIC)
        train(service, access, auto)
        train(service, dashboard, before, edit_source=self.emails['m007'])
        report = service.execute_autonomous_mail(access, (auto,), announce=False)
        if report is None:
            raise ValueError(f'Автопилот не выполнил {access.id}.')
        destination = self.workspace.destination(Event.MAIL_APPROVAL)
        flow = MailFlow(service, destination.chat_id, destination.thread_id)
        await publish_mail_flow(Publication(self.bot, self.journal, 'today/mail/summary'), destination, service, alerts=False)
        for line in flow.summary().lines:
            if line.urgent:
                service.mark_telegram_sent(f'urgent:{line.item}')

    async def live_meeting(self) -> None:
        event, recipients = self.meeting(LIVE_MEETING, self.today)
        budget, client = (self.emails[item] for item in ('m018', 'm023'))
        body = (f'# {event.title}\n'
                '## Вопросы на согласование\n'
                f'- {budget.subject}. {budget.body}\n'
                f'- {client.subject}. {client.body}\n'
                '## Поручения\n'
                f'- [ ] Сверить обоснование переноса бюджета Q1; исполнитель: Наталья Павлова; срок: {self.friday}\n'
                f'- [ ] Проверить готовность интеграции к запрошенной дате; исполнитель: Павел Егоров; срок: {self.tomorrow}')
        draft = self.live.stage_protocol(f'{SOURCE}:committee', body, event.end, recipients, announced=True)
        await self.post('today/protocol', Event.PROTOCOL_APPROVAL, send_draft, self.live, draft)

    async def live_task(self, body: str) -> None:
        if self.journal.delivered('today/overdue'):
            return
        with self.live.registry() as registry:
            protocol = parse_protocol(body, HISTORY_PROTOCOL, meeting_day=self.previous_day)
            ids = registry.approve(protocol)
            task, = (item for item in registry.assignments(self.today) if item.id in ids and item.overdue(self.today))
            notice = registry.overdue_notice(task)
        await self.post('today/overdue', Event.ESCALATION, send_assignment_notice,
                        self.live, notice.message, notice.kind, notice.task_id, overdue_controls=True)

    async def run(self) -> None:
        check_plan(self.workspace)
        history = self.yesterday(8, 30)
        body = self.history_body()
        await self.post('yesterday/plan', Event.DAY_PLAN_UPDATED, send_plan, history,
                        expanded_day=self.previous_day, cards=False, interactive=False, prepared=history.plan(self.previous_day))
        await self.mail_history()
        await self.meeting_history(body)
        await self.chat_history()
        self.replay_mail_results()
        await self.live_mail()
        await self.live_meeting()
        await self.live_task(body)
        await send_plan(ExistingPlan(self.bot), self.workspace.destination(Event.DAY_PLAN_UPDATED), self.live,
                        workspace=self.workspace, prepared=self.live.plan())
        await self.post('today/assistant', Event.CONVERSATION, send_welcome, examples=(
            'Какие письма сейчас ждут моего решения?',
            'Что ответить «Ромашке-Ритейл» по сроку интеграции?',
            'Что просрочено и кому напомнить?',
        ))
        self.journal.data['completed'] = True
        self.journal.save()


def link_profiles(source: Path, target: Path) -> None:
    overrides = source / 'profiles'
    if overrides.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        (target / 'profiles').symlink_to(overrides.resolve(), target_is_directory=True)


def copy_preview(settings: Settings, profile: str, workspace: Workspace, root: Path) -> tuple[Settings, Workspace]:
    active = settings.active()
    demo = replace(active, state=root / 'demo', dataset=active.data_for(profile), dataset_profile=profile)
    directory = active.state / profile
    source = directory / 'assistant.sqlite3'
    if source.is_file():
        target = demo.state / profile / source.name
        target.parent.mkdir(parents=True)
        with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)) as origin, \
             closing(sqlite3.connect(target)) as destination:
            origin.backup(destination)
            with destination:
                if destination.execute("SELECT 1 FROM sqlite_master WHERE name='mail_flow_sessions'").fetchone():
                    destination.execute('DELETE FROM mail_flow_sessions')
    link_profiles(active.state, demo.state)
    path = root / 'telegram-plan.json'
    if workspace.plan_path and workspace.plan_path.is_file():
        atomic_write(path, workspace.plan_path.read_bytes())
    else:
        # The preview can simulate editing the existing message even on machines without the runtime.
        snapshot = replace(workspace, plan_message_id=1, plan_pinned=True).snapshot()
        atomic_write(path, json.dumps(snapshot).encode())
    return demo, replace(workspace, plan_path=path)


async def seed(settings: Settings, workspace: Workspace, profile: str, bot, scratch: Path) -> None:
    # Use the active directory once. Scope and IDs then match the polling bot.
    service = Service(settings, profile)
    today = service.today()
    stamp = datetime.combine(today, time(18), service.profile.timezone)
    service.clock = lambda: stamp
    prefix = service.directory / f'seed-history-{workspace.chat_id}'
    with prefix.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        journal = Journal(prefix.with_suffix('.json'), _scope(service), today)
        if journal.data['completed']:
            return
        # Yesterday's approved actions are reconstructed in a separate ledger.
        history = replace(service.settings, state=scratch, dataset=service.dataset,
                          dataset_profile=profile, mail_matrix=False)
        link_profiles(service.settings.state, scratch)
        await Seed(service, history, workspace, bot, journal).run()


async def run(args) -> None:
    settings = Settings.load(args.env_file, demo=True)
    if not settings.env().get('ASSISTANT_DATASET'):
        raise ValueError('Для истории Telegram задайте ASSISTANT_DATASET с набором задачи 7 и архивом протоколов.')
    workspace = Workspace.load(settings.topics)
    profile = settings.chats().get(settings.topic_owner)
    with TemporaryDirectory(prefix='.seed-history-', dir=Path.cwd()) as temporary:
        root = Path(temporary)
        if args.dry_run:
            profile = profile or settings.dataset_profile
            settings, workspace = copy_preview(settings, profile, workspace, root)
            bot = PreviewBot(workspace.thread_id(Event.DAY_PLAN_UPDATED))
            await seed(settings, workspace, profile, bot, root / 'history')
            print('\nИтого · ' + ', '.join(f'{method} в теме {thread}: {count}'
                                           for (method, thread), count in sorted(bot.counts.items())))
            return
        token = settings.dotenv().get('TELEGRAM_BOT_TOKEN')
        if not token or not profile:
            raise ValueError('В .env нужны TELEGRAM_BOT_TOKEN и профиль владельца форума в TELEGRAM_CHATS.')
        check_plan(workspace)
        async with Bot(token) as bot:
            await seed(settings, workspace, profile, bot, root / 'history')
        print('История и вводные опубликованы. Повторный запуск использует журнал.')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true', help='Показать публикации без вызовов Telegram.')
    parser.add_argument('--env-file', type=Path, default=Path('.env'))
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except (OSError, ValueError, TelegramError, sqlite3.Error) as exc:
        if isinstance(exc, TelegramError):
            parser.exit(1, f'Ошибка Telegram · {type(exc).__name__}.\n')
        parser.exit(1, f'{exc}\n')


if __name__ == '__main__':
    main()
