from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path
from types import TracebackType

from .models import Action, Email, Proposal, category_key, normalize


def email_content(email: Email) -> dict[str, str]:
    return {
        'from_name': email.from_name, 'from_email': email.from_email,
        'sender_role': email.sender_role, 'to': email.to, 'subject': email.subject,
        'body': email.body, 'category': email.category,
    }


def _fingerprint(email: Email) -> str:
    fields = {key: normalize(value) for key, value in email_content(email).items()}
    fields['category'] = category_key(email.category)
    return hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class Correction:
    email: dict[str, str]
    answer: Proposal


class Corrections:
    def __init__(self, path: str | Path | sqlite3.Connection = ':memory:') -> None:
        self._owns_db = not isinstance(path, sqlite3.Connection)
        self._db = sqlite3.connect(path) if self._owns_db else path
        with self._transaction():
            self._db.execute('''
                CREATE TABLE IF NOT EXISTS corrections (
                    id INTEGER PRIMARY KEY,
                    profile_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    email_json TEXT NOT NULL,
                    proposal_json TEXT NOT NULL,
                    UNIQUE (profile_id, fingerprint)
                )
            ''')
            self._db.execute('''
                CREATE TABLE IF NOT EXISTS correction_log (
                    id INTEGER PRIMARY KEY,
                    profile_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    source TEXT NOT NULL,
                    rules_json TEXT NOT NULL
                )
            ''')

    def _transaction(self):
        return self._db if self._owns_db else nullcontext()

    def __enter__(self) -> Corrections:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 traceback: TracebackType | None) -> None:
        if self._owns_db:
            self._db.close()

    def save(self, profile_id: str, email: Email, answer: Proposal) -> None:
        with self._transaction():
            self._db.execute('''
                INSERT OR REPLACE INTO corrections (profile_id, fingerprint, email_json, proposal_json)
                VALUES (?, ?, ?, ?)
            ''', (profile_id, _fingerprint(email), json.dumps(email_content(email), ensure_ascii=False),
                  json.dumps(asdict(answer), ensure_ascii=False)))

    @staticmethod
    def _decode(raw: str) -> Proposal:
        data = json.loads(raw)
        return Proposal(Action(data['action']), data['reason'], data['route'])

    def find(self, profile_id: str, email: Email) -> Proposal | None:
        row = self._db.execute('''
            SELECT proposal_json FROM corrections WHERE profile_id = ? AND fingerprint = ?
        ''', (profile_id, _fingerprint(email))).fetchone()
        return self._decode(row[0]) if row else None

    @staticmethod
    def similar(email: Email, recent: tuple[Correction, ...]) -> Proposal | None:
        for correction in recent:
            previous = correction.email
            if (normalize(previous['from_email']) == normalize(email.from_email)
                    and normalize(previous['subject']) == normalize(email.subject)
                    and category_key(previous['category']) == category_key(email.category)):
                return correction.answer
        return None

    def recent(self, profile_id: str, limit: int = 8) -> tuple[Correction, ...]:
        rows = self._db.execute('''
            SELECT email_json, proposal_json FROM corrections
            WHERE profile_id = ? ORDER BY id DESC LIMIT ?
        ''', (profile_id, limit))
        return tuple(Correction(json.loads(email), self._decode(answer)) for email, answer in rows)

    def match(self, profile_id: str, email: Email) -> Proposal | None:
        return self.find(profile_id, email) or self.similar(email, self.recent(profile_id, -1))

    def remember(self, profile_id: str, kind: str, source: str, rules: list) -> None:
        with self._transaction():
            self._db.execute(
                'INSERT INTO correction_log (profile_id, kind, source, rules_json) VALUES (?, ?, ?, ?)',
                (profile_id, kind, source, json.dumps(rules, ensure_ascii=False)),
            )

    def remember_mail(self, profile_id: str, email: Email, rule: str) -> None:
        self.remember(profile_id, 'mail', _fingerprint(email), [rule])

    def has_matrix_review(self, profile_id: str, email: Email) -> bool:
        return self._db.execute(
            "SELECT 1 FROM correction_log WHERE profile_id=? AND kind='mail' AND source=? "
            "AND json_extract(rules_json, '$[0]') LIKE 'Квадрант почты:%' LIMIT 1",
            (profile_id, _fingerprint(email)),
        ).fetchone() is not None

    def protocol_rules(self, profile_id: str) -> list[tuple[str, str, str]]:
        rules = {}
        for (payload,) in self._db.execute(
            "SELECT rules_json FROM correction_log WHERE profile_id=? AND kind='protocol' ORDER BY id DESC",
            (profile_id,),
        ):
            for kind, old, new in json.loads(payload):
                rules.setdefault((kind, old), new)
        return [(kind, old, new) for (kind, old), new in rules.items()]

    def learned_count(self, profile_id: str) -> int:
        edits = self._db.execute('SELECT COUNT(*) FROM correction_log WHERE profile_id=?',
                                 (profile_id,)).fetchone()[0]
        legacy = self._db.execute("""
            SELECT COUNT(*) FROM corrections AS c WHERE c.profile_id=? AND NOT EXISTS (
                SELECT 1 FROM correction_log AS l
                WHERE l.profile_id=c.profile_id AND l.kind='mail' AND l.source=c.fingerprint
            )
            """, (profile_id,)).fetchone()[0]
        return edits + legacy
