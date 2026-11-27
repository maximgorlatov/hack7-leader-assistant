from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, time, timedelta
from html import escape

from .autonomy import mail_decision_id
from .delivery import ADDRESS, materialize
from .mail_cards import MailCard, _shorten
from .mail_groups import mail_key
from .mail_matrix import MatrixMark, Quadrant
from .models import Action, Email, category_key, normalize
from .morning import _quantity, compact_text, day_label
from .proactive import reply_draft
from .service import Service, _decision, _email
from .triage import CUSTOMER, EXTERNAL, MANAGEMENT, MONEY, PEOPLE

URGENT = re.compile(
    r'\b(?:срочно|asap|urgent)\b|\b(?:срок\w*|дедлайн\w*|ответ\w*|соглас\w*|нужно|до|к)'
    r'\b[^.!?\n]{0,38}\bсегодня\b|\bсегодня\b[^.!?\n]{0,28}\b(?:до\s+\d|крайний срок|дедлайн)'
)
DATE = re.compile(r'\b(?:срок\w*|дедлайн\w*|до|к)\b\s*[:—-]?\s*(\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}(?:\.\d{4})?)')
VIP = {'руководитель руководителя', 'начальство', 'руководство', 'ключевой клиент', 'vip', 'vip-клиент'}
SECTION = {
    'auto': 'Ушло само',
    'digest': 'В сводку (без ответа)',
    'delegated': 'Поручено',
    'done': 'Разобрано',
    'later': 'Отложено',
    'waiting': 'Ждут тебя',
    'review': 'Ждут контрольного вопроса',
}
PAGE_SIZE = 12
QUESTIONS = 5


def is_urgent(mail: Email, today: date) -> bool:
    text = normalize(f'{mail.subject}\n{mail.body}')
    if mail.urgent or URGENT.search(text):
        return True
    for value in DATE.findall(text):
        formats = ('%Y-%m-%d',) if '-' in value else ('%d.%m.%Y', '%d.%m')
        for fmt in formats:
            try:
                target = datetime.strptime(value if fmt != '%d.%m' else f'{value}.{today.year}',
                                           '%d.%m.%Y' if fmt == '%d.%m' else fmt).date()
            except ValueError:
                continue
            if target == today:
                return True
    return False


def line_for(mail: Email, action: str, *, width: int = 115) -> str:
    author = compact_text(mail.from_name or mail.from_email or 'Отправитель не указан', 32)
    topic = compact_text(mail.subject or 'Без темы', 57)
    return _shorten(f'{author} · {topic} · {action}', width)


@dataclass(frozen=True)
class FlowState:
    summary: int | None = None
    pinned: bool = False
    digest: str = ''
    section: str = ''
    page: int = 0
    queue: int | None = None
    active: tuple[tuple[int, int], ...] = ()
    position: int = 1
    generation: int = 0
    singles: tuple[int, ...] = ()
    lane: int = 0


@dataclass(frozen=True)
class FlowLine:
    section: str
    text: str
    urgent: bool = False
    item: int = 0
    review: str = ''
    lane: int = 0


@dataclass(frozen=True)
class Summary:
    day: date
    lines: tuple[FlowLine, ...]
    waiting: int
    backlog: int

    def heading(self, *, historical: bool = False) -> str:
        counts = Counter(line.section for line in self.lines)
        prefix = day_label(self.day) if historical else 'Сегодня'
        total = _quantity(len(self.lines), ('письмо', 'письма', 'писем'))
        sentence = (f'{prefix} {total}\n'
                    f'Ушло само {counts["auto"]} · в сводку без ответа {counts["digest"]} · '
                    f'поручено {counts["delegated"]} · ждут тебя {counts["waiting"]}')
        other = [f'{SECTION[key].lower()} {counts[key]}' for key in ('done', 'later', 'review') if counts[key]]
        if self.backlog:
            other.append(f'в очереди со вчера и раньше {self.backlog}')
        return sentence + ('\n' + ' · '.join(other).capitalize() if other else '')


@dataclass(frozen=True)
class QueueView:
    state: FlowState
    cards: tuple[MailCard, ...]
    remaining: int
    remember: MailCard | None
    mark: MatrixMark | None = None
    question: tuple[int, Email, int] | None = None


class MailFlow:
    def __init__(self, service: Service, chat: int, thread: int) -> None:
        self.service = service
        self.target = f'{chat}:{thread}'

    def _state(self, db) -> FlowState:
        row = db.execute('SELECT payload FROM mail_flow_sessions WHERE target=?', (self.target,)).fetchone()
        if not row:
            return FlowState()
        data = json.loads(row[0])
        data['active'] = tuple(tuple(pair) for pair in data['active'])
        data['singles'] = tuple(data['singles'])
        return FlowState(**data)

    def state(self) -> FlowState:
        with self.service.database() as db:
            return self._state(db)

    def _save(self, db, state: FlowState) -> None:
        db.execute('INSERT INTO mail_flow_sessions VALUES (?, ?) '
                   'ON CONFLICT(target) DO UPDATE SET payload=excluded.payload',
                   (self.target, json.dumps(asdict(state))))

    def update(self, **fields) -> FlowState:
        with self.service.database() as db, db:
            db.execute('BEGIN IMMEDIATE')
            state = replace(self._state(db), **fields)
            self._save(db, state)
            return state

    def _order(self, db, groups):
        service = self.service
        organization = service.organization()
        now = service.clock()
        today = service.today()
        scheduled = {row['item']: row for row in db.execute('SELECT * FROM mail_queue_order')}
        demo = {row[0] for row in db.execute('SELECT item FROM mail_matrix_demo')} if service.settings.mail_matrix else set()
        actions = [item for item in service._telegram_mail_actions(db, include_sent=True, groups=groups)
                   if (not demo or item[0] in demo) and self._available(scheduled.get(item[0]), now)]
        def priority(item):
            identifier, mail, *_ = item
            moved = scheduled.get(identifier)
            received = mail.received.replace(tzinfo=mail.received.tzinfo or service.profile.timezone)
            skipped = moved['skipped'] if moved else 0
            if service.settings.mail_matrix:
                mark = service._matrix_mark(db, identifier)
                return bool(skipped), self._lane(mark), skipped, received, identifier
            urgency, vip = self._priority(mail, today, organization)
            return (bool(skipped), skipped, not urgency, not vip, received, identifier)

        return sorted(actions, key=priority)

    def ordered_mail(self) -> tuple[Email, ...]:
        with self.service.database() as db:
            return tuple(mail for _, mail, *_ in self._order(db, self.service._mail_groups(db)))

    @staticmethod
    def _lane(mark: MatrixMark | None) -> int:
        return (QUESTIONS if mark.question else mark.quadrant) if mark else 0

    def _priority(self, mail, today, organization):
        profile = self.service.profile
        roles = {normalize(mail.sender_role), normalize(organization.sender_role(mail, profile.id))}
        vip_senders = {normalize(value) for value in profile.vip_senders}
        vip = bool(roles & VIP or vip_senders & {normalize(mail.from_name), normalize(mail.from_email)})
        return is_urgent(mail, today), vip

    @staticmethod
    def _available(scheduled, now):
        return not (scheduled and scheduled['deferred_until']
                    and datetime.fromisoformat(scheduled['deferred_until']) > now)

    def alerted(self, key: str) -> bool:
        with self.service.database() as db:
            return self.service._telegram_sent(db, key)

    def summary(self, *, day: date | None = None) -> Summary:
        service = self.service
        today = day or service.today()
        with service.database() as db:
            groups = service._mail_groups(db)
            matrix = service.settings.mail_matrix and day is None
            demo = {row[0] for row in db.execute('SELECT item FROM mail_matrix_demo')} if matrix else set()
            actions = self._order(db, groups)
            eligible = {item[0] for item in actions}
            now = service.clock()
            scheduled = {row['item']: row for row in db.execute('SELECT * FROM mail_queue_order')}
            draft_keys = {row[0] for row in db.execute('SELECT artifact FROM smtp_drafts')}
            sent_keys = {row[0] for row in db.execute('SELECT artifact FROM smtp_deliveries')}
            accepted_keys = {row[0] for row in db.execute('SELECT artifact FROM smtp_sent_copies')}
            reply_keys = {}
            for source_id, artifact in db.execute('SELECT source_id, artifact FROM mail_reply_artifacts ORDER BY rowid'):
                reply_keys.setdefault(source_id, []).append(artifact)
            lines = []
            backlog = 0
            for group in groups.values():
                first = group[0]
                item = first['id']
                decision = _decision(first)
                proposal = service._mail_proposal(db, item)
                assignee = decision.assignee.name if decision.assignee else ''
                order = scheduled.get(item)
                mark = service._matrix_mark(db, item) if matrix else None
                lane = self._lane(mark)
                for row in group:
                    if matrix and (not lane or demo and row['id'] not in demo):
                        continue
                    if not matrix and row['received_day'] != today.isoformat():
                        if item in eligible and row['received_day'] < today.isoformat():
                            backlog += 1
                        continue
                    mail = _email(row)
                    resolution = row['resolution']
                    identity = mail_decision_id(mail)
                    artifacts = reply_keys.get(mail.id) or reply_keys.get(_email(first).id) or ()
                    delivered = accepted_keys if mail.imap else sent_keys
                    delivery = ('Ответ отправлен' if any(key in delivered for key in artifacts)
                                else 'Сохранён черновик' if any(key in draft_keys for key in artifacts)
                                else 'Ответ в очереди' if mail.imap else 'Ответ подготовлен')
                    if decision.action == Action.DELEGATE or resolution == 'delegate' or (
                        resolution == 'autonomous' and proposal and proposal.key.kind == 'delegate'
                    ):
                        section, action = 'delegated', f'Поручено{f" {assignee}" if assignee else ""}'
                    elif resolution == 'autonomous' or decision.action == Action.AUTO:
                        section = 'auto'
                        action = delivery if mail.imap or resolution == 'matrix_routine' else 'Ответил'
                    elif decision.action in (Action.DIGEST, Action.IGNORE):
                        section = 'digest'
                        action = 'В сводку' if decision.action == Action.DIGEST else 'Отфильтровано'
                    elif resolution:
                        section = 'done'
                        if resolution in ('reply', 'approved_proposal'):
                            action = delivery
                        else:
                            action = {'reject': 'Без ответа', 'matrix_reviewed_digest': 'В сводку'}.get(
                                resolution, 'Решение принято')
                    elif not self._available(order, now):
                        local = datetime.fromisoformat(order['deferred_until']).astimezone(service.profile.timezone)
                        section, action = 'later', f'Вернётся {local:%d.%m, %H:%M}'
                    elif item in eligible:
                        section, action = 'waiting', 'Ждёт решения'
                    else:
                        section, action = 'review', 'После контрольного вопроса'
                    lines.append(FlowLine(section, line_for(mail, action), is_urgent(mail, today), row['id'],
                                          identity if resolution == 'autonomous'
                                          and not service._telegram_sent(db, f'reviewed:{identity}') else '', lane))
            return Summary(today, tuple(lines), len(eligible), backlog)

    def resolve_question(self, item: int, quadrant: Quadrant, generation: int) -> None:
        service = self.service
        with service.database() as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                state = self._state(db)
                if state.generation != generation or state.active != ((item, 0),):
                    return
                service._correct_mail_matrix(db, item, quadrant)
                self._save(db, replace(state, active=(), generation=state.generation + 1))
            materialize(db, service.directory)

    @staticmethod
    def _batch_key(card: MailCard):
        mail, proposal, response = card.mail, card.proposal, card.response
        if card.review or card.digest_preferred or response.revision != 1 or proposal.amount_kopecks is not None:
            return None
        category = category_key(mail.category)
        if response.assignee:
            if category and category != 'входящие':
                return 'delegate', category, response.assignee, proposal.respond_by
            return None
        if not ADDRESS.fullmatch(mail.reply_address) or not response.text:
            return None
        text = response.text
        if text == reply_draft(mail, card.decision) and not card.decision.draft:
            text = reply_draft(replace(mail, subject='[тема письма]'), card.decision)
        elif not proposal.as_written and proposal.text in text:
            text = proposal.text
        if category in ('', 'входящие'):
            category = next((kind for kind in (MONEY, PEOPLE, CUSTOMER, MANAGEMENT, EXTERNAL)
                             if card.decision.reason.startswith(kind)), '')
        if not category:
            return None
        return 'reply', category, proposal.key, normalize(text)

    def approve_batch(self, generation: int) -> None:
        service = self.service
        with service.database() as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                state = self._state(db)
                if generation != state.generation or len(state.active) < 2:
                    return
                for item, revision in state.active:
                    service._current_card(service._card(db, item), revision)
                for item, revision in state.active:
                    service._finish_mail_card(db, item, revision)
            materialize(db, service.directory)
        if service.settings.managed_mail:
            service._process_managed_mail()

    def view(self, operation: str = '', generation: int | None = None, *, lane: int = 0) -> QueueView:
        service = self.service
        if operation == 'approve' and generation is not None:
            self.approve_batch(generation)
            operation = ''
        with service.database() as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                state = self._state(db)
                if generation is not None and generation != state.generation:
                    operation = ''
                if service.settings.mail_matrix and operation == 'open':
                    if lane != state.lane:
                        state = replace(state, lane=lane, active=(), position=1, generation=state.generation + 1)
                        self._save(db, state)
                if operation in ('skip', 'later') and state.active:
                    if operation == 'later':
                        now = service.clock().astimezone(service.profile.timezone)
                        deadline = datetime.combine(now.date(), time(15), now.tzinfo)
                        if now >= deadline:
                            deadline += timedelta(days=1)
                        deferred, skipped = deadline.isoformat(), 0
                    else:
                        skipped = db.execute('SELECT coalesce(max(skipped), 0) + 1 FROM mail_queue_order').fetchone()[0]
                        deferred = None
                    db.executemany('INSERT INTO mail_queue_order VALUES (?, ?, ?) '
                                   'ON CONFLICT(item) DO UPDATE SET skipped=excluded.skipped, '
                                   'deferred_until=excluded.deferred_until',
                                   ((item, skipped, deferred) for item, _ in state.active))
                groups = service._mail_groups(db)
                ordered = self._order(db, groups)
                marks = ({item[0]: service._matrix_mark(db, item[0]) for item in ordered}
                         if service.settings.mail_matrix else {})
                if state.lane:
                    ordered = [item for item in ordered if self._lane(marks.get(item[0])) == state.lane]
                pending = {item[0]: item[1] for item in ordered}
                active = tuple(pair for pair in state.active if pair[0] in pending)
                if operation == 'single':
                    state = replace(state, singles=tuple(dict.fromkeys((*state.singles, *(item for item, _ in active)))))
                    active = active[:1]
                elif operation in ('skip', 'later'):
                    active = ()
                position = state.position
                if operation not in ('skip', 'later'):
                    position += sum(item not in pending for item, _ in state.active)
                if not ordered:
                    position = 1
                active_cards = []
                question = None
                mark = None
                first_item = active[0][0] if active else ordered[0][0] if ordered else None
                if first_item is not None:
                    mark = marks.get(first_item)
                if mark and mark.question:
                    mail = pending[first_item]
                    question = first_item, mail, len(groups[mail_key(mail)])
                elif active:
                    active_cards = [service._card(db, item, group=groups[mail_key(pending[item])]) for item, _ in active]
                elif ordered:
                    identifier, mail, *_ = ordered[0]
                    first = service._card(db, identifier, group=groups[mail_key(mail)])
                    active_cards.append(first)
                    signature = self._batch_key(first) if identifier not in state.singles else None
                    if signature:
                        organization = service.organization()
                        today = service.today()
                        priority = self._priority(mail, today, organization)
                        skipped = {row[0] for row in db.execute('SELECT item FROM mail_queue_order WHERE skipped > 0')}
                        for item, candidate, *_ in ordered[1:]:
                            if (item in state.singles or (item in skipped) != (identifier in skipped)
                                    or self._lane(marks.get(item)) != self._lane(mark)
                                    or self._priority(candidate, today, organization) != priority):
                                continue
                            group = groups[mail_key(candidate)]
                            preview = service._card(db, item, group=group, persist=False)
                            if self._batch_key(preview) == signature:
                                # Commit the exact drafts shown when the group is first presented.
                                active_cards.append(service._card(db, item, group=group))
                selection = tuple((card.item, card.response.revision) for card in active_cards)
                if question:
                    selection = ((question[0], 0),)
                if selection != state.active or operation in ('skip', 'later', 'single'):
                    state = replace(state, active=selection, position=position, generation=state.generation + 1)
                    self._save(db, state)
                remember = None
                for item, payload in db.execute('SELECT item, payload FROM mail_card_responses ORDER BY item DESC'):
                    saved = json.loads(payload)
                    if saved['edited'] and saved['finished'] and not saved['skipped'] and saved['remembered'] is None:
                        remember = service._card(db, item)
                        break
        return QueueView(state, tuple(active_cards), len(ordered), remember, mark, question)


def pages(lines: list[str], *, heading: str, prefix: str = '') -> tuple[str, ...]:
    output = []
    for start in range(0, len(lines), PAGE_SIZE):
        body = '\n'.join(lines[start:start + PAGE_SIZE])
        output.append(f'{heading}\n{prefix}<blockquote expandable>{escape(body, quote=False)}</blockquote>')
    return tuple(output) or (heading,)
