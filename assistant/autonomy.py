from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from hashlib import sha256

from .authority import format_rub
from .mail_groups import mail_key
from .models import Email, category_key, normalize
from .triage import INTERNAL_ROLES, Triage

_CURRENCY = re.compile(r'[₽€$]|\b\d[\d., ]*\s*(?:руб\w*|доллар\w*|евро|usd|eur)\b', re.I)
_EXTERNAL_ACTION = re.compile(
    r'\b(?:отправ\w*|напиш\w*|свяж\w*|соглас\w*|сообщ\w*|подтверд\w*|обещ\w*)\b[^.!?]{0,60}'
    r'\b(?:партнер\w*|поставщик\w*|клиент\w*|внешн\w*)\b', re.I,
)


def mail_decision_id(email: Email) -> str:
    return sha256(json.dumps(mail_key(email), ensure_ascii=False).encode()).hexdigest()[:24]


class Feedback(StrEnum):
    CONFIRMED = 'confirmed'
    EDITED = 'edited'
    CANCELLED = 'cancelled'


@dataclass(frozen=True)
class DecisionKey:
    kind: str
    subject: str
    assignee: str = ''

    def __post_init__(self) -> None:
        if self.kind == 'delegate' and category_key(self.subject) and self.assignee.strip():
            object.__setattr__(self, 'subject', category_key(self.subject))
            object.__setattr__(self, 'assignee', normalize(self.assignee))
        elif self.kind == 'reply' and self.subject.strip() and not self.assignee:
            object.__setattr__(self, 'subject', self.subject.strip())
        else:
            raise ValueError('Нужен тип письма и ID исполнителя либо ID шаблона ответа.')

    @property
    def storage_key(self) -> str:
        return json.dumps([self.kind, self.subject, self.assignee], ensure_ascii=False)


@dataclass(frozen=True)
class MailDecision:
    key: DecisionKey
    text: str
    # These flags come from the decision builder, never from the approval callback.
    personnel: bool = False
    customer_commitment: bool = False
    external: bool = False
    amount_kopecks: int | None = None
    respond_by: datetime | date | None = None
    as_written: bool = False

    def __post_init__(self) -> None:
        if not self.text.strip():
            raise ValueError('Нужен текст распоряжения или ответа.')
        if self.amount_kopecks is not None and (
            type(self.amount_kopecks) is not int or self.amount_kopecks <= 0
        ):
            raise ValueError('Укажите положительную сумму в копейках.')

    @property
    def template_text(self) -> str | None:
        if self.key.kind != 'reply':
            return None
        text = ' '.join(self.text.split())
        if self.amount_kopecks is not None and text == f'Согласован расход {format_rub(self.amount_kopecks)}.':
            return 'Согласован расход {amount}.'
        return text

@dataclass(frozen=True)
class Trust:
    key: DecisionKey
    confirmations: int
    enabled: bool
    threshold: int
    review_required: bool = False

    @property
    def automatic(self) -> bool:
        return self.enabled and not self.review_required and self.confirmations >= self.threshold


def allowed(triage: Triage, email: Email, decision: MailDecision) -> bool:
    organization = triage.organization
    profile = triage.profile
    amount = decision.amount_kopecks
    if (decision.personnel or decision.customer_commitment or decision.external
            or (amount is not None and amount > profile.expense_limit_rub * 100)):
        return False

    # Verify internal identities using the same address convention as the service.
    sender_id, _, domain = email.from_email.casefold().partition('@')
    sender = organization.resolve(sender_id) if domain == 'company.example' else None
    if sender is None:
        return False
    role = organization.sender_role(email, profile.id)
    category = category_key(email.category)
    if (normalize(role) not in INTERNAL_ROLES or normalize(email.sender_role) == 'клиент'
            or category in {'клиент', 'клиенты', 'обращения_клиентов', 'партнеры', 'внешние_запросы'}):
        return False
    if decision.key.kind == 'delegate':
        target = organization.resolve(decision.key.assignee)
        if target is None or normalize(target.id) != decision.key.assignee:
            return False
        if normalize(organization.role_of(target, profile.id)) not in INTERNAL_ROLES:
            return False
        if email.category and category_key(email.category) not in ('', 'входящие', decision.key.subject):
            return False

    verified_expense = triage._expense_amount(email, role)
    authorized = amount is not None and amount == verified_expense
    if (not authorized and (amount is not None or _CURRENCY.search(f'{email.subject} {email.body}'))
            or _EXTERNAL_ACTION.search(normalize(decision.text))):
        return False
    if triage._needs_approval(email, role, expense_authorized=authorized):
        return False
    # Approval constraints apply to both the received request and the outgoing action.
    outgoing = Email(email.id, email.received, email.from_name, email.from_email, email.sender_role,
                     email.to, '', decision.text, '')
    if _CURRENCY.search(decision.text):
        return (authorized and decision.key.kind == 'reply'
                and normalize(decision.text).rstrip('.') == normalize(f'Согласован расход {format_rub(amount)}'))
    return triage._needs_approval(outgoing, role) is None


class Autonomy:
    """Store trust in the caller's SQLite transaction, alongside decision execution."""

    def __init__(self, db: sqlite3.Connection, profile_id: str, threshold: int = 10) -> None:
        if type(threshold) is not int or threshold < 1:
            raise ValueError('Порог подтверждений должен быть положительным целым числом.')
        self.db = db
        self.profile_id = profile_id
        self.threshold = threshold
        db.execute("""
            CREATE TABLE IF NOT EXISTS autonomy_trust (
                profile_id TEXT NOT NULL, key TEXT NOT NULL,
                confirmations INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1,
                template_text TEXT, review_required INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (profile_id, key)
            )
        """)
        if not any(row[1] == 'review_required' for row in db.execute('PRAGMA table_info(autonomy_trust)')):
            try:
                db.execute('ALTER TABLE autonomy_trust ADD COLUMN review_required INTEGER NOT NULL DEFAULT 0')
            except sqlite3.OperationalError as exc:
                if 'duplicate column name' not in str(exc):
                    raise
        db.execute("""
            CREATE TABLE IF NOT EXISTS autonomy_feedback (
                profile_id TEXT NOT NULL, key TEXT NOT NULL, decision_id TEXT NOT NULL,
                feedback TEXT NOT NULL, PRIMARY KEY (profile_id, key, decision_id)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS autonomy_reports (
                profile_id TEXT NOT NULL, decision_id TEXT NOT NULL, report TEXT NOT NULL,
                resolution TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (profile_id, decision_id)
            )
        """)

    def _ensure(self, key: DecisionKey) -> tuple[str, str]:
        scope = (self.profile_id, key.storage_key)
        self.db.execute('INSERT OR IGNORE INTO autonomy_trust (profile_id, key) VALUES (?, ?)', scope)
        return scope

    def status(self, key: DecisionKey) -> Trust:
        row = self.db.execute(
            'SELECT confirmations, enabled, review_required FROM autonomy_trust WHERE profile_id=? AND key=?',
            (self.profile_id, key.storage_key),
        ).fetchone()
        count, enabled, review = row if row is not None else (0, 1, 0)
        return Trust(key, count, bool(enabled), self.threshold, bool(review))

    def statuses(self) -> tuple[Trust, ...]:
        return tuple(
            Trust(DecisionKey(*json.loads(key)), count, bool(enabled), self.threshold, bool(review))
            for key, count, enabled, review in self.db.execute(
                'SELECT key, confirmations, enabled, review_required FROM autonomy_trust WHERE profile_id=? ORDER BY key',
                (self.profile_id,),
            )
        )

    def set_enabled(self, key: DecisionKey, enabled: bool) -> Trust:
        scope = self._ensure(key)
        self.db.execute(
            'UPDATE autonomy_trust SET enabled=?, review_required=CASE WHEN ? THEN review_required ELSE 0 END, '
            'confirmations=CASE WHEN ? THEN confirmations ELSE 0 END WHERE profile_id=? AND key=?',
            (enabled, enabled, enabled, *scope),
        )
        return self.status(key)

    def can_execute(self, decision: MailDecision) -> bool:
        scope = (self.profile_id, decision.key.storage_key)
        row = self.db.execute(
            'SELECT confirmations, enabled, template_text, review_required FROM autonomy_trust '
            'WHERE profile_id=? AND key=?', scope,
        ).fetchone()
        return bool(row and row[1] and row[0] >= self.threshold and not row[3] and row[2] == decision.template_text)

    def record(self, decision: MailDecision, decision_id: str, feedback: Feedback, *, eligible: bool) -> Trust:
        if not decision_id.strip():
            raise ValueError('Укажите ID исходного решения.')
        key = decision.key
        feedback = Feedback(feedback)
        if not eligible:
            return self.status(key)
        scope = self._ensure(key)
        prior = self.db.execute(
            'SELECT feedback FROM autonomy_feedback WHERE profile_id=? AND key=? AND decision_id=?',
            (*scope, decision_id),
        ).fetchone()
        # An edit or cancellation supersedes a confirmation, including replayed callbacks.
        if prior is not None and (feedback == Feedback.CONFIRMED or prior[0] != Feedback.CONFIRMED):
            return self.status(key)
        self.db.execute("""
            INSERT INTO autonomy_feedback VALUES (?, ?, ?, ?)
            ON CONFLICT (profile_id, key, decision_id) DO UPDATE SET feedback=excluded.feedback
        """, (*scope, decision_id, feedback))
        if feedback == Feedback.CONFIRMED:
            text = decision.template_text
            self.db.execute(
                'UPDATE autonomy_trust SET '
                'confirmations=enabled + CASE WHEN template_text IS ? OR review_required THEN confirmations ELSE 0 END, '
                'template_text=?, review_required=0 WHERE profile_id=? AND key=?', (text, text, *scope),
            )
        elif feedback == Feedback.EDITED:
            self.db.execute('UPDATE autonomy_trust SET review_required=1 WHERE profile_id=? AND key=?', scope)
        else:
            self.db.execute('UPDATE autonomy_trust SET confirmations=0, template_text=NULL, review_required=0 '
                            'WHERE profile_id=? AND key=?', scope)
        return self.status(key)

    def execution(self, decision_id: str) -> tuple[str, str] | None:
        row = self.db.execute(
            'SELECT report, resolution FROM autonomy_reports WHERE profile_id=? AND decision_id=?',
            (self.profile_id, decision_id),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def save_execution(self, decision_id: str, text: str, resolution: str) -> None:
        self.db.execute('INSERT INTO autonomy_reports VALUES (?, ?, ?, ?, ?)',
                        (self.profile_id, decision_id, text, resolution, resolution != 'autonomous'))

    def pending_reports(self) -> tuple[tuple[str, str], ...]:
        return tuple((key, text) for key, text in self.db.execute(
            'SELECT decision_id, report FROM autonomy_reports WHERE profile_id=? AND sent=0 ORDER BY rowid',
            (self.profile_id,),
        ))

    def acknowledge_report(self, decision_id: str) -> None:
        self.db.execute('UPDATE autonomy_reports SET sent=1 WHERE profile_id=? AND decision_id=?',
                        (self.profile_id, decision_id))
