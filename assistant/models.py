from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from datetime import datetime
from email.utils import getaddresses
from enum import StrEnum
from pathlib import Path

DATASET = Path('/home/dev/Claude/Хакатон/materials_2611/dataset')
DEFAULT_PROFILE = Path('profiles/ivan_petrov.yaml')


def normalize(value: str) -> str:
    return ' '.join(value.casefold().replace('ё', 'е').split())


def category_key(value: str) -> str:
    return re.sub(r'[\s_-]+', '_', normalize(value)).strip('_')


class Action(StrEnum):
    ASK = 'спросить_руководителя'
    DELEGATE = 'делегировать'
    AUTO = 'авто'
    DIGEST = 'в_сводку'
    IGNORE = 'игнорировать'


@dataclass(frozen=True)
class Email:
    id: str
    received: datetime
    from_name: str
    from_email: str
    sender_role: str
    to: str
    subject: str
    body: str
    category: str
    message_id: str = ''
    references: str = ''
    reply_to: str = ''
    urgent: bool = False
    imap: bool = False

    @property
    def reply_address(self) -> str:
        return self.reply_to or self.from_email

    @classmethod
    def from_row(cls, row: dict[str, str]) -> Email:
        return cls(
            id=row['id'], received=datetime.fromisoformat(row['received']),
            from_name=row['from_name'], from_email=row['from_email'],
            sender_role=row['sender_role'], to=row['to'], subject=row['subject'],
            body=row['body'], category=row.get('category') or '',
            message_id=row.get('message_id', ''), references=row.get('references', ''),
            reply_to=row.get('reply_to', ''), urgent=row.get('urgent') is True, imap=row.get('imap') is True,
        )


def read_inbox(path: str | Path) -> list[Email]:
    with Path(path).open(encoding='utf-8-sig', newline='') as handle:
        return [Email.from_row(row) for row in csv.DictReader(handle)]


@dataclass(frozen=True)
class Person:
    id: str
    name: str
    position: str
    role_for_leader: str
    reports_to: str


@dataclass(frozen=True)
class Organization:
    people: tuple[Person, ...]

    @classmethod
    def load(cls, path: str | Path) -> Organization:
        with Path(path).open(encoding='utf-8-sig', newline='') as handle:
            return cls(tuple(Person(**row) for row in csv.DictReader(handle)))

    def resolve(self, selector: str) -> Person | None:
        key = normalize(selector)
        if not key:
            return None
        matches = [p for p in self.people if key in (normalize(p.id), normalize(p.name))]
        if not matches:
            matches = [p for p in self.people if key in normalize(p.position)]
        return matches[0] if len(matches) == 1 else None

    def sender_role(self, email: Email, leader_id: str) -> str:
        local_part, _, domain = email.from_email.casefold().partition('@')
        # Идентификаторы pXX в синтетической оргструктуре соответствуют company.example.
        if domain == 'company.example':
            sender = self.resolve(local_part)
            if sender is not None:
                return self.role_of(sender, leader_id)
        return email.sender_role

    def role_of(self, person: Person, leader_id: str) -> str:
        leader = self.resolve(leader_id)
        if leader is None or person.role_for_leader == 'руководитель руководителя':
            return person.role_for_leader
        if leader.reports_to == person.id:
            return 'руководитель руководителя'
        if person.reports_to == leader.id:
            return 'подчинённый'
        return 'коллега'

    def addresses_management(self, email: Email, leader_id: str) -> bool:
        for _, address in getaddresses([email.to]):
            local_part, _, domain = address.casefold().partition('@')
            if domain == 'company.example':
                person = self.resolve(local_part)
                if person and self.role_of(person, leader_id) == 'руководитель руководителя':
                    return True
        return False


@dataclass(frozen=True)
class Proposal:
    action: Action
    reason: str
    route: str | None = None
