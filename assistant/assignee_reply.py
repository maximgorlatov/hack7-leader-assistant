"""Что сотрудник ответил на поручение: статус, суть и следующий шаг для руководителя.

Короткие однозначные ответы («ок», «готово») разбираются правилами без модели, остальное — моделью
с запасным разбором по правилам, чтобы ответ сотрудника никогда не терялся.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

DONE, ACCEPTED, BLOCKED, RESCHEDULE, QUESTION = 'done', 'accepted', 'blocked', 'reschedule', 'question'
LABELS = {
    DONE: '✅ Выполнено',
    ACCEPTED: '👍 Принял в работу',
    BLOCKED: '⛔ Нужна помощь',
    RESCHEDULE: '📅 Просит перенести срок',
    QUESTION: '❓ Вопрос',
}
NEXT = {
    DONE: 'Проверьте результат и подтвердите закрытие.',
    ACCEPTED: 'Ничего не нужно, работа идёт.',
    BLOCKED: 'Снимите препятствие или поручите это другому.',
    RESCHEDULE: 'Согласуйте новый срок или оставьте прежний.',
    QUESTION: 'Ответьте исполнителю.',
}
# Что бот отвечает сотруднику сразу.
ANSWER = {
    DONE: 'Отметил: выполнено. Передал Ивану на подтверждение.',
    ACCEPTED: 'Принято, передал Ивану.',
    BLOCKED: 'Понял, передал Ивану, что нужна помощь.',
    RESCHEDULE: 'Передал Ивану просьбу о переносе срока. Пока срок прежний.',
    QUESTION: 'Передал вопрос Ивану.',
}

_DONE = re.compile(r'\b(готов[оа]?|сделал[аи]?|сделано|выполнил[аи]?|выполнено|отправил[аи]?|закрыл[аи]?|скинул[аи]?)\b', re.I)
_ACCEPTED = re.compile(r'^\W*(ок(ей)?|ok|окей|понял[аи]?|принял[аи]?|принято|хорошо|договорились|сделаю|беру|в работе|займусь|да)\b', re.I)
_BLOCKED = re.compile(r'\b(нужен|нужна|нужно|нужны|не могу|не получается|нет доступа|доступ|мешает|заблокир|без \w+ не)', re.I)
_RESCHEDULE = re.compile(r'\b(не успева|не успею|перенес|перенест|сдвин|позже|продли|ещё (день|дня|неделю)|еще (день|дня|неделю))', re.I)


@dataclass(frozen=True)
class Understood:
    status: str
    summary: str
    next_step: str
    original: str = ''

    def for_leader(self) -> str:
        # Руководитель видит слова исполнителя дословно; пересказ модели — только для длинных ответов.
        quote = ' '.join(self.original.split())
        if quote and len(quote) <= 240:
            return f'{LABELS[self.status]}. «{quote}»'
        return f'{LABELS[self.status]}. {self.summary}'


def by_rules(text: str) -> Understood:
    compact = ' '.join(text.split())
    short = compact if len(compact) <= 240 else compact[:239] + '…'
    if _RESCHEDULE.search(compact):
        status = RESCHEDULE
    elif _BLOCKED.search(compact):
        status = BLOCKED
    elif compact.rstrip().endswith('?'):
        status = QUESTION
    elif _DONE.search(compact) and not re.search(r'\bне\s+(готов|сделал|выполнил)', compact, re.I):
        status = DONE
    else:
        status = ACCEPTED
    return Understood(status, short, NEXT[status], compact)


def _obvious(text: str) -> Understood | None:
    compact = ' '.join(text.split())
    if len(compact.split()) > 4:
        return None
    if _ACCEPTED.search(compact) and not _DONE.search(compact):
        return Understood(ACCEPTED, compact, NEXT[ACCEPTED], compact)
    if _DONE.search(compact) and not compact.endswith('?') and not re.search(r'\bне\b', compact, re.I):
        return Understood(DONE, compact, NEXT[DONE], compact)
    return None


SCHEMA = {
    'type': 'object',
    'properties': {
        'status': {'type': 'string', 'enum': [DONE, ACCEPTED, BLOCKED, RESCHEDULE, QUESTION]},
        'summary': {'type': 'string'},
        'next_step': {'type': 'string'},
    },
    'required': ['status', 'summary', 'next_step'],
    'additionalProperties': False,
}
SYSTEM = (
    'Ты ИИ-помощник руководителя. Сотрудник ответил на поручение руководителя в Telegram. '
    'Определи статус: done — работа сделана и сдана; accepted — принял, сделает; blocked — не может продолжить '
    'без чьей-то помощи, доступа, денег или решения; reschedule — просит другой срок или не успевает; '
    'question — задаёт вопрос руководителю. '
    'summary — суть ответа для руководителя одной фразой, от третьего лица, с конкретикой из ответа '
    '(что сделано, что нужно, какой срок называет), до 200 знаков. '
    'next_step — что конкретно сделать руководителю, одной короткой фразой; для accepted — '
    '«Ничего не нужно, работа идёт.». Не выдумывай того, чего нет в ответе.'
)


def understand(text: str, *, title: str, name: str, settings: dict | None = None) -> Understood:
    if quick := _obvious(text):
        return quick
    if (settings or {}).get('CHAT_PROVIDER', '').strip().lower() != 'claude':
        return by_rules(text)  # без модели (офлайн-проверки, закрытый контур) — разбор по правилам
    try:
        from .meeting_model import meeting_json
        data = meeting_json(SYSTEM, f'Поручение: «{title}». Исполнитель: {name}.\nОтвет исполнителя: {text}',
                            SCHEMA, settings=settings, step='Разбор ответа исполнителя', timeout=45)
        status = data['status'] if data.get('status') in LABELS else by_rules(text).status
        summary = ' '.join(str(data.get('summary') or '').split())[:240] or by_rules(text).summary
        step = ' '.join(str(data.get('next_step') or '').split())[:200] or NEXT[status]
        return Understood(status, summary, step, ' '.join(text.split()))
    except Exception:  # модель недоступна — ответ всё равно не теряем
        return by_rules(text)
