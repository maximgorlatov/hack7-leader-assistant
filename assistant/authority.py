from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing, nullcontext
from dataclasses import asdict
from pathlib import Path

from .models import Email, category_key, normalize

EXPENSE_CATEGORIES = frozenset({
    'деньги', 'деньги_и_бюджеты', 'финансы', 'расходы', 'внутренние_расходы',
})
_INTERNAL_EXPENSE = re.compile(
    r'(?:прошу |просим )?(?:согласовать|согласуйте|утвердить|утвердите) '
    r'(?:разовые )?(?:внутренние )?расходы(?: на [а-яa-z -]+?)? '
    r'(?:на сумму |в размере )?(?P<rubles>[0-9]{1,3}(?: [0-9]{3})+|[0-9]+)'
    r'(?:[,.](?P<cents>[0-9]{1,2}))? ?(?:₽|руб(?:\.|лей|ля|ль)?)[.!]?'
)
_OTHER_AUTHORITY = re.compile(
    r'\b(?:бюджет\w*|скидк\w*|инвестиц\w*|клиент\w*|руководств\w*|начальств\w*|'
    r'контракт\w*|договор\w*|зарплат\w*|кадр\w*|персонал\w*|'
    r'сотрудник\w*|преми\w*|оффер\w*|ваканси\w*|поставк\w*|директор\w*)\b'
)


def expense_kopecks(email: Email, limit_rub: int) -> int | None:
    """Recognize one explicit expense approval request with an exact RUB amount."""
    if (not limit_rub or category_key(email.category) not in EXPENSE_CATEGORIES
            or _OTHER_AUTHORITY.search(normalize(f'{email.subject} {email.body}'))):
        return None
    body = normalize(email.body)
    request = _INTERNAL_EXPENSE.fullmatch(body)
    subject = normalize(email.subject)
    if request is None or (re.search(r'\d|₽|%', subject) and subject != body):
        return None
    rubles = request['rubles'].replace(' ', '').lstrip('0')
    if len(rubles) > len(str(limit_rub)):
        return None
    amount = int(rubles or '0') * 100 + int((request['cents'] or '').ljust(2, '0'))
    return amount if 0 < amount <= limit_rub * 100 else None


def format_rub(kopecks: int) -> str:
    rubles, cents = divmod(kopecks, 100)
    whole = f'{rubles:,}'.replace(',', ' ')
    return f'{whole},{cents:02d} ₽' if cents else f'{whole} ₽'


def record_expense(database: str | Path | sqlite3.Connection, profile_id: str, email: Email,
                   amount: int, limit_rub: int) -> None:
    payload = json.dumps(asdict(email), default=str, ensure_ascii=False, sort_keys=True)
    fingerprint = hashlib.sha256(payload.encode()).hexdigest()
    connection = nullcontext(database) if isinstance(database, sqlite3.Connection) else closing(sqlite3.connect(database))
    with connection as db, (nullcontext() if db.in_transaction else db):
        db.execute("""
            CREATE TABLE IF NOT EXISTS expense_approvals (
                profile_id TEXT NOT NULL, email_id TEXT NOT NULL,
                approved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                amount_kopecks INTEGER NOT NULL, limit_rub INTEGER NOT NULL,
                sender TEXT NOT NULL, subject TEXT NOT NULL, fingerprint TEXT NOT NULL,
                PRIMARY KEY (profile_id, email_id)
            )
        """)
        db.execute("""
            INSERT INTO expense_approvals
            (profile_id, email_id, amount_kopecks, limit_rub, sender, subject, fingerprint)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (profile_id, email_id) DO NOTHING
        """, (profile_id, email.id, amount, limit_rub, email.from_email, email.subject, fingerprint))
        saved = db.execute(
            'SELECT fingerprint FROM expense_approvals WHERE profile_id=? AND email_id=?',
            (profile_id, email.id),
        ).fetchone()
        if saved[0] != fingerprint:
            raise ValueError(f'Письмо {email.id} отличается от ранее утверждённого запроса')
