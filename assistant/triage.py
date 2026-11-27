from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path

from .authority import EXPENSE_CATEGORIES, expense_kopecks, format_rub, record_expense
from .corrections import Corrections
from .models import (
    DATASET, DEFAULT_PROFILE, Action, Email, Organization, Person, Proposal,
    category_key, normalize, read_inbox,
)
from .profile import Profile, Rule, load_profile
from .providers import DraftProposal, ProviderError, TrainingExample, TriageProvider, TriageRequest, make_provider

MONEY = 'Денежные решения и бюджеты утверждает руководитель.'
PEOPLE = 'Кадровые решения утверждает руководитель.'
CUSTOMER = 'Обязательства перед клиентом утверждает руководитель.'
MANAGEMENT = 'Переписка с вышестоящим руководством требует подтверждения.'
EXTERNAL = 'Внешние выступления и обязательства требуют подтверждения руководителя.'

REQUIRED_APPROVAL = {
    'деньги': MONEY,
    'деньги_и_бюджеты': MONEY,
    'бюджет': MONEY,
    'бюджеты': MONEY,
    'финансы': MONEY,
    'расходы': MONEY,
    'внутренние_расходы': MONEY,
    'кадры': PEOPLE,
    'кадровые_решения': PEOPLE,
    'обязательства': CUSTOMER,
    'обязательства_клиентам': CUSTOMER,
    'обязательства_перед_клиентами': CUSTOMER,
    'руководство': MANAGEMENT,
    'письма_руководству': MANAGEMENT,
    'внешнее_выступление': EXTERNAL,
    'внешние_выступления': EXTERNAL,
    'внешние_обязательства': EXTERNAL,
    'внешние': EXTERNAL,
}

# Для писем без точной категории ловим явные формулировки, требующие решения.
APPROVAL_SIGNALS = (
    (MONEY, re.compile(
        r'\b(?:скидк\w*|закупк\w*|смет\w*|перераспредел\w* бюджет\w*|'
        r'платн\w* (?:лицензи\w*|подписк\w*)|зарплат\w*|преми\w*)\b|'
        r'\b(?:соглас\w*|утвер\w*|подтверд\w*)\b[^.!?]{0,45}\b(?:бюджет\w*|расход\w*|оплат\w*|платеж\w*|счет\w*)\b|'
        r'\b(?:выдели\w*|нуж\w*|запрос\w*|увеличи\w*)\b[^.!?]{0,30}\b(?:бюджет\w*|расход\w*|финансировани\w*)\b|'
        r'\b(?:купить|приобрести|оплат\w*|перечислить)\b'
    )),
    (PEOPLE, re.compile(
        r'\b(?:оффер\w*|отпуск\w*|увольн\w*|найм\w*|сокращение штата|'
        r'(?:нанять|принять|перевести|повысить) (?:на работу|сотрудник\w*|кандидат\w*)|кадров\w* решени\w*)\b'
    )),
    (CUSTOMER, re.compile(
        r'\b(?:обязательств\w* (?:перед клиент\w*|клиент\w*)|(?:гарантиру|обеща)\w* клиент\w*|'
        r'подтвер[дж]\w*[^.!?]{0,45}(?:срок\w* (?:запуск\w*|поставк\w*|работ\w*)|запуск будет))\b'
    )),
    (MANAGEMENT, re.compile(
        r'\b(?:письм\w* руководству|ответ\w* (?:руководству|коммерческому директору)|'
        r'(?:для|к) совет\w* директор\w*)\b'
    )),
    (EXTERNAL, re.compile(
        r'\b(?:внешн\w* обязательств\w*|(?:подписа\w*|заключи\w*|согласовать)\b[^.!?]{0,45}'
        r'\b(?:договор\w*|контракт\w*))\b'
    )),
)
CLIENT_APPROVAL = re.compile(
    r'\b(?:подтвер[дж]\w*|гарантиру\w*|обеща\w*|обязу\w*)\b[^.!?]{0,75}'
    r'\b(?:срок\w*|услови\w*|постав\w*|запуск\w*|внедр\w*|дат\w*|до \d{1,2})\b'
)
SPEAKER_INVITATION = re.compile(r'\b(?:приглаша\w*|приглашени\w*)[^.!?]{0,65}(?:спикер\w*|выступить)\b')
INVITATION_DECLINE = re.compile(r'\bотклон\w* внешн\w* приглашени\w*\b')

INTERNAL_ROLES = ('подчиненный', 'коллега')
CUSTOMER_REQUEST_ROLES = ('клиент', *INTERNAL_ROLES)
UNTYPED_CATEGORIES = ('', 'входящие')
DIGEST_REASON = 'Включить информацию в сводку и выделить риски и отклонения.'
SALES_REASON = 'Передать запрос в продажи и отразить итог в сводке.'
SERVICE_REASON = 'Передать разбор клиентскому сервису и отразить итог в сводке.'
OPERATIONS_REASON = ('Передать внутренний запрос на подготовку. Выполнение — после необходимых '
                     'согласований и проверки полномочий. Если требуется кадровое решение, дождаться его.')
OPERATIONS_CATEGORIES = (
    'доступ', 'доступы', 'пропуск', 'пропуска', 'техника', 'оборудование',
    'учетная_запись', 'учетные_записи', 'учетки', 'настройки', 'ит_поддержка',
)
OPERATIONS_REQUEST = (
    r'\b(?:нуж\w*|прошу|просим|можно|помоги\w*|выда\w*|предостав\w*|'
    r'оформи\w*|настро(?:ить|йте|им)|созда\w*|подключ\w*|восстанов\w*|замени\w*|'
    r'сброс\w*|разблокир\w*|открой\w*)\b'
)
OPERATIONS_RESOURCE = (
    r'\b(?:доступ\w*|пропуск\w*|ноутбук\w*|компьютер\w*|монитор\w*|оборудовани\w*|'
    r'техник\w*|учетн\w* запис\w*|учетк\w*|настройк\w*|парол\w*|принтер\w*|почтов\w* ящик\w*|vpn)\b'
)

# Правила по умолчанию применяются после настроек профиля и обязательных проверок.
DEFAULT_ROUTING = (
    Rule(Action.IGNORE, 'Информационная рассылка.', categories=('рассылка',)),
    Rule(Action.DIGEST, DIGEST_REASON, categories=('отчет', 'статус', 'fyi', 'к_сведению'),
         sender_roles=INTERNAL_ROLES),
    Rule(Action.AUTO, 'Внутренняя встреча. Проверить защищённые блоки перед переносом.',
         categories=('календарь',), sender_roles=INTERNAL_ROLES),
    Rule(Action.DELEGATE, SALES_REASON, categories=('продажи',), sender_roles=CUSTOMER_REQUEST_ROLES,
         route='sales'),
    Rule(Action.DELEGATE, SERVICE_REASON, categories=('клиенты', 'жалоба'),
         sender_roles=CUSTOMER_REQUEST_ROLES, route='service'),
    Rule(Action.IGNORE, 'Информационная рассылка.', categories=UNTYPED_CATEGORIES,
         sender_roles=('рассылка',)),
    Rule(Action.DIGEST, DIGEST_REASON, categories=UNTYPED_CATEGORIES, sender_roles=INTERNAL_ROLES,
         patterns=(r'^(?:fyi\b|к сведению\b)(?!.*\b(?:прошу|просим|согласу\w*|утвер\w*|подтверд\w*)\b)',)),
    Rule(Action.DELEGATE, SALES_REASON, categories=UNTYPED_CATEGORIES, sender_roles=CUSTOMER_REQUEST_ROLES,
         patterns=(r'\b(?:кп|коммерческ\w* предложени\w*)\b',), route='sales'),
    Rule(Action.DELEGATE, SERVICE_REASON, categories=UNTYPED_CATEGORIES,
         sender_roles=CUSTOMER_REQUEST_ROLES, patterns=(r'\b(?:жалоб\w*|претензи\w*)\b',), route='service'),
    Rule(Action.DELEGATE, OPERATIONS_REASON, categories=OPERATIONS_CATEGORIES,
         sender_roles=INTERNAL_ROLES, route='access'),
    Rule(Action.DELEGATE, OPERATIONS_REASON, sender_roles=INTERNAL_ROLES,
         patterns=(rf'^(?=.*{OPERATIONS_REQUEST})(?=.*{OPERATIONS_RESOURCE})',), route='access'),
)


class Mode(StrEnum):
    RULES = 'rules-only'
    HYBRID = 'rules+llm'


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str
    source: str
    assignee: Person | None = None
    route: str | None = None
    expense_kopecks: int | None = None
    draft: str | None = None


class Triage:
    def __init__(self, profile: Profile, organization: Organization,
                 provider: TriageProvider | None = None, corrections: Corrections | None = None,
                 *, mode: Mode | None = None, examples: tuple[TrainingExample, ...] = ()) -> None:
        self.profile = profile
        self.organization = organization
        self.provider = provider
        self.corrections = corrections
        self.mode = Mode(mode.lower()) if mode is not None else (Mode.HYBRID if provider is not None else Mode.RULES)
        if self.mode == Mode.HYBRID and provider is None:
            raise ValueError('Для rules+llm нужен провайдер')
        self.examples = examples
        selectors = profile.routes.copy()
        if profile.operations_assignee is not None:
            selectors['access'] = profile.operations_assignee
        self.routes = {}
        for route, selector in selectors.items():
            person = organization.resolve(selector)
            if person is not None:
                self.routes[route] = person

    def _needs_approval(self, email: Email, sender_role: str, *, expense_authorized: bool = False) -> str | None:
        category = category_key(email.category)
        required = REQUIRED_APPROVAL.get(category)
        if required and required != MONEY:
            return required
        if ('руководитель руководителя' in (normalize(sender_role), normalize(email.sender_role))
                or self.organization.addresses_management(email, self.profile.id)):
            return MANAGEMENT

        text = normalize(f'{email.subject}\n{email.body}')
        if any(normalize(sender) in (normalize(email.from_email), normalize(email.from_name))
               for sender in self.profile.vip_senders):
            return 'VIP-отправитель по профилю.'
        if any(category_key(item) == category or normalize(item) in text
               for item in self.profile.always_ask):
            return 'Тема из списка «Всегда ко мне» в профиле.'
        for reason, pattern in APPROVAL_SIGNALS:
            if reason != MONEY and pattern.search(text):
                return reason
        if CLIENT_APPROVAL.search(text) and (normalize(sender_role) == 'клиент' or re.search(r'\bклиент\w*\b', text)):
            return CUSTOMER
        for rule in self.profile.approval_rules:
            if rule.matches(email, sender_role):
                return rule.reason
        if not expense_authorized and (required == MONEY or any(
            reason == MONEY and pattern.search(text) for reason, pattern in APPROVAL_SIGNALS
        )):
            return MONEY
        speaker = SPEAKER_INVITATION.search(text) or (
            category == 'приглашение' and re.search(r'\b(?:спикер\w*|выступить)\b', text)
        )
        if speaker:
            can_decline = any(INVITATION_DECLINE.search(normalize(item))
                              for item in self.profile.allowed_without_confirmation)
            if not can_decline or not any(rule.action == Action.IGNORE and rule.matches(email, sender_role)
                                          for rule in self.profile.routing_rules):
                return EXTERNAL
        return None

    def _expense_amount(self, email: Email, role: str) -> int | None:
        if (self.profile.require_expense_confirmation or not self.profile.expense_limit_rub
                or category_key(email.category) not in EXPENSE_CATEGORIES):
            return None
        local_part, _, domain = email.from_email.casefold().partition('@')
        if (normalize(role) in INTERNAL_ROLES and domain == 'company.example'
                and self.organization.resolve(local_part) is not None):
            return expense_kopecks(email, self.profile.expense_limit_rub)
        return None

    def _decision(self, proposal: Proposal, source: str) -> Decision:
        if not isinstance(proposal, Proposal) or not isinstance(proposal.action, Action):
            raise ValueError('Некорректное действие')
        if not isinstance(proposal.reason, str) or not proposal.reason.strip():
            raise ValueError('Нужна текстовая причина')
        draft = proposal.draft if isinstance(proposal, DraftProposal) else None
        if proposal.action == Action.DELEGATE:
            if not isinstance(proposal.route, str) or proposal.route not in self.routes:
                raise ValueError('Для делегирования нужен однозначный маршрут по оргструктуре')
            return Decision(proposal.action, proposal.reason.strip(), source,
                            self.routes[proposal.route], proposal.route, draft=draft)
        if proposal.route is not None:
            raise ValueError('Маршрут допустим только для делегирования')
        return Decision(proposal.action, proposal.reason.strip(), source, draft=draft)

    def classify(self, email: Email) -> Decision:
        role = self.organization.sender_role(email, self.profile.id)
        amount = self._expense_amount(email, role)
        approval = self._needs_approval(email, role, expense_authorized=amount is not None)
        saved = self.corrections.match(self.profile.id, email) if self.corrections is not None else None
        if approval is not None:
            if saved is not None and saved.action == Action.ASK:
                approval = f'{approval} {saved.reason}'
            return Decision(Action.ASK, approval, 'mandatory')
        if saved is not None and saved.action == Action.ASK:
            return self._decision(saved, 'correction')
        if amount is not None:
            return Decision(Action.AUTO, f'Расход {format_rub(amount)} в лимите профиля.',
                            'authority', expense_kopecks=amount)

        examples = ()
        if self.corrections is not None:
            examples = self.corrections.recent(self.profile.id)
            if saved is not None:
                try:
                    return self._decision(saved, 'correction')
                except ValueError:
                    return Decision(Action.ASK, 'Уточните сохранённую правку для текущей оргструктуры.', 'correction')
        for rule in (*self.profile.routing_rules, *DEFAULT_ROUTING):
            if rule.matches(email, role):
                try:
                    return self._decision(Proposal(rule.action, rule.reason, rule.route), 'rule')
                except ValueError:
                    return Decision(Action.ASK, 'Для правила не настроен маршрут по оргструктуре.', 'rule')

        if self.mode == Mode.RULES:
            return Decision(Action.ASK, 'Подходящего правила нет.', 'no_rule')

        request = TriageRequest(email, self.profile, role, self.routes.copy(), examples, self.examples)
        try:
            return self._decision(self.provider.classify(request), self.provider.name)
        except (ProviderError, ValueError):
            return Decision(Action.ASK, 'Провайдер не вернул корректное решение.', 'provider_error')

    def process(self, email: Email, journal: str | Path | sqlite3.Connection) -> Decision:
        decision = self.classify(email)
        if decision.expense_kopecks is not None:
            record_expense(journal, self.profile.id, email, decision.expense_kopecks,
                           self.profile.expense_limit_rub)
        return decision

    def correct(self, email: Email, proposal: Proposal) -> Decision:
        if self.corrections is None:
            raise ValueError('Для сохранения правки нужен SQLite-файл')
        role = self.organization.sender_role(email, self.profile.id)
        if self._needs_approval(email, role) is not None:
            raise ValueError('Обязательное подтверждение закреплено правилом')
        decision = self._decision(proposal, 'correction')
        self.corrections.save(self.profile.id, email, Proposal(decision.action, decision.reason, decision.route))
        return decision


def add_mode_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument('--mode', type=str.lower, choices=list(Mode),
                        help='По умолчанию rules-only. Параметр --provider включает rules+llm.')
    parser.add_argument('--provider', choices=('stub', 'codex', 'claude'),
                        help='Провайдер rules+llm, по умолчанию stub.')


def mode_and_provider(mode: Mode | None, provider: str | None) -> tuple[Mode, TriageProvider | None]:
    mode = Mode(mode) if mode is not None else (Mode.HYBRID if provider else Mode.RULES)
    if mode == Mode.RULES and provider:
        raise ValueError('--provider используется только с rules+llm')
    return mode, make_provider(provider or 'stub', os.environ) if mode == Mode.HYBRID else None


def main() -> int:
    parser = argparse.ArgumentParser(description='Локальная классификация синтетического письма')
    parser.add_argument('email_id', help='Идентификатор письма из inbox.csv')
    parser.add_argument('--dataset', type=Path, default=DATASET)
    parser.add_argument('--profile', type=Path, default=DEFAULT_PROFILE)
    add_mode_arguments(parser)
    parser.add_argument('--corrections', type=Path, help='Путь к SQLite с правками')
    parser.add_argument('--journal', type=Path, default=Path('assistant.sqlite3'),
                        help='SQLite-журнал утверждённых расходов')
    parser.add_argument('--correct', type=Action, choices=list(Action))
    parser.add_argument('--reason')
    parser.add_argument('--route')
    args = parser.parse_args()
    if args.correct is not None and (args.corrections is None or not args.reason):
        parser.error('Для --correct укажите --corrections и --reason')
    if args.correct is None and (args.reason is not None or args.route is not None):
        parser.error('--reason и --route используются вместе с --correct')
    try:
        mode, provider = mode_and_provider(args.mode, args.provider)
    except ValueError as exc:
        parser.error(str(exc))

    inbox = read_inbox(args.dataset / 'inbox.csv')
    email = next((email for email in inbox if email.id == args.email_id), None)
    if email is None:
        parser.error(f'Письмо {args.email_id} отсутствует в inbox.csv')
    with Corrections(args.corrections or ':memory:') as corrections:
        triage = Triage(load_profile(args.profile), Organization.load(args.dataset / 'org_structure.csv'),
                        provider, corrections, mode=mode)
        try:
            decision = (triage.process(email, args.journal) if args.correct is None else
                        triage.correct(email, Proposal(args.correct, args.reason, args.route)))
        except (ValueError, sqlite3.Error) as exc:
            parser.error(str(exc))
    payload = asdict(decision)
    if decision.expense_kopecks is None:
        del payload['expense_kopecks']
    if decision.draft is None:
        del payload['draft']
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return int(decision.source == 'provider_error')


if __name__ == '__main__':
    raise SystemExit(main())
