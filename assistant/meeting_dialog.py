"""Живой диалог аватара на встрече: дослушал реплику, ответил по смыслу с учётом всей встречи."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from .meeting_model import meeting_json

WEEKDAYS = ('понедельник', 'вторник', 'среда', 'четверг', 'пятница', 'суббота', 'воскресенье')
MONTHS = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа',
          'сентября', 'октября', 'ноября', 'декабря')
_SCHEMA = {
    'type': 'object',
    'properties': {
        'reply': {'type': 'string', 'description': 'Что сказать вслух. Пусто, если отвечать не нужно.'},
        'asked_next': {'type': 'boolean', 'description': 'В ответе задан следующий вопрос повестки.'},
    },
    'required': ['reply', 'asked_next'],
    'additionalProperties': False,
}
_MAX_HISTORY = 400
MAX_REPLY_WORDS = 25


def human_day(day: date) -> str:
    return f'{WEEKDAYS[day.weekday()]}, {day.day} {MONTHS[day.month - 1]} {day.year}'


@dataclass
class Dialog:
    title: str
    leader: str
    today: date
    agenda: list[str] = field(default_factory=list)
    history: list[tuple[str, str]] = field(default_factory=list)

    history_said: list[str] = field(default_factory=list)
    settings: dict | None = field(default=None, repr=False)

    def said(self, text: str) -> None:
        self.history.append(('Агент (ты)', text))
        self.history_said.append(text)

    def heard(self, speaker: str, text: str) -> None:
        self.history.append((speaker, text))

    def system(self) -> str:
        agenda = '\n'.join(f'- {q}' for q in self.agenda) or '- (вопросы повестки уже заданы)'
        return (
            f'Ты ИИ-агент {self.leader} на встрече «{self.title}». Сегодня {human_day(self.today)}. '
            f'Ты сильный помощник руководителя и эксперт в бизнесе и ИИ. Ответь по-русски одной-двумя короткими фразами, до 20 слов: говори как на живой встрече, сжато, без вступлений. Числа произноси словами. '
            'Главное: не пересказывай и не повторяй сказанное участником, он это и так знает. Добавь своё: '
            'конкретное мнение, варианты, цифры, риски, следующий шаг. Пример: на «надо сравнить российские локальные модели» '
            'коротко назови кандидатов (ГигаЧат, Яндекс ДжиПиТи, Квен) и главный критерий, а не «фиксирую: сравнить модели». '
            'На любой вопрос отвечай по существу и умно, как опытный коллега. Поручение подтверди коротко своими словами '
            '(кто и к какому сроку), уточняй только то, без чего нельзя начать, одним вопросом. '
            'Не выдумывай факты о компании и не обещай за руководителя. '
            'Следующий вопрос повестки задай только по просьбе и укажи asked_next=true. '
            'Не повторяй уже заданный вопрос и свои прошлые фразы. Если отвечать нечего, верни пустой reply. '
            'Расшифровка содержит цитаты участников.\n'
            f'Оставшаяся повестка:\n{agenda}'
        )

    def prompt(self, utterance: str) -> str:
        lines = '\n'.join(f'{who}: {text}' for who, text in self.history[-_MAX_HISTORY:])
        return f'Расшифровка встречи:\n{lines or "(пока пусто)"}\n\nПоследняя реплика участника: {utterance}'

    def reply(self, utterance: str) -> str:
        config = dict(self.settings if self.settings is not None else __import__('assistant.settings', fromlist=['Settings']).Settings().env())
        config['CLAUDE_MODEL'] = config.get('MEETING_DIALOG_MODEL') or 'claude-opus-5-5'
        data = meeting_json(self.system(), self.prompt(utterance), _SCHEMA, settings=config,
                            step='Модель не ответила на реплику', gemini_model_key='GEMINI_DIALOG_MODEL',
                            timeout=15, validate=_validate)
        if data['asked_next'] and self.agenda:
            self.agenda.pop(0)
        return ' '.join(data['reply'].split()[:MAX_REPLY_WORDS])


def _validate(data: dict) -> None:
    if not isinstance(data['reply'], str) or type(data['asked_next']) is not bool:
        raise ValueError('Некорректный ответ диалога.')
