"""Живой диалог аватара на встрече: дослушал реплику, ответил по смыслу с учётом всей встречи."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import date

from .meeting_services import gemini_json, model_method
from .model_usage import model_call
from .providers import ChatProvider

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
}
_MAX_HISTORY = 400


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
    provider: ChatProvider | None = field(default=None, repr=False)

    def said(self, text: str) -> None:
        self.history.append(('Агент (ты)', text))
        self.history_said.append(text)

    def heard(self, speaker: str, text: str) -> None:
        self.history.append((speaker, text))

    def system(self) -> str:
        agenda = '\n'.join(f'- {q}' for q in self.agenda) or '- (вопросы повестки уже заданы)'
        return (
            f'Ты ИИ-агент {self.leader}, к тебе обращаются «Агент» на онлайн-встрече «{self.title}». Сегодня {human_day(self.today)}. '
            'Ты участвуешь голосом: ведёшь протокол, отвечаешь на вопросы, уточняешь поручения. '
            'Тебе дают расшифровку встречи и последнюю реплику участника. Ответь на неё по сути, '
            'как живой внимательный коллега: коротко, 1–3 предложения, до 45 слов, разговорным русским, '
            'без списков, эмодзи и разметки. Числа и даты пиши словами так, как их произносят. '
            'Если тебя спросили — ответь. Если дали поручение или договорились — коротко повтори, '
            'кто, что и к какому сроку, и скажи, что записал в протокол; не хватает исполнителя или срока — спроси. '
            'Если реплика обрывочная — ответь на то, что понял; переспрашивай, только если совсем непонятно. '
            'Если ответили на твой вопрос — коротко отреагируй. Сам новых вопросов повестки не задавай и не перебивай, '
            'спрашивай только уточнение, если без него не ответить. Повестку задавай, только если попросят '
            'своими словами (тогда asked_next=true). Не повторяй вопрос, который уже задал и на который ещё не ответили. '
            'Даты, числа и имена повторяй ровно так, как их сказал участник. '
            'Не выдумывай факты о компании, людях и цифрах: чего нет в расшифровке и повестке, того ты не знаешь — '
            'так и скажи и предложи записать вопрос в протокол. Не давай обещаний за руководителя. '
            'Тебе передают реплику, только если к тебе обратились или отвечают на твой вопрос. '
            'Спросили мнение — выскажи его по сути, опираясь на сказанное на встрече.\n'
            f'Оставшиеся вопросы повестки из прошлого протокола:\n{agenda}\n'
            'Верни только JSON {"reply": "...", "asked_next": true|false}.'
        )

    def prompt(self, utterance: str) -> str:
        lines = '\n'.join(f'{who}: {text}' for who, text in self.history[-_MAX_HISTORY:])
        return f'Расшифровка встречи:\n{lines or "(пока пусто)"}\n\nПоследняя реплика участника: {utterance}'

    def reply(self, utterance: str) -> str:
        system, prompt = self.system(), self.prompt(utterance)
        if self.provider is not None:
            data = _parse(self.provider.respond(f'{system}\n\n{prompt}'))
        else:
            try:
                data = _gemini(system, prompt)
            except (RuntimeError, OSError, ValueError, KeyError, TypeError, TimeoutError) as exc:
                print(f'Диалог: Gemini недоступен ({type(exc).__name__}), отвечает Claude', flush=True)
                data = _claude(system, prompt)
        text = ' '.join(str(data.get('reply') or '').split())
        if data.get('asked_next') and self.agenda:
            self.agenda.pop(0)
        return text


def _parse(text: str) -> dict:
    text = text.strip()
    fenced = re.fullmatch(r'```(?:json)?\s*\n(.*?)\n?```', text, re.S | re.I)
    data = json.loads(fenced[1] if fenced else text)
    if not isinstance(data, dict):
        raise ValueError('ответ не объект')
    return data


def _gemini(system: str, prompt: str) -> dict:
    model = os.environ.get('GEMINI_DIALOG_MODEL', 'gemini-3.5-flash-lite')
    with model_call('gemini', model) as usage:
        response = gemini_json(model_method(model), {
            'systemInstruction': {'parts': [{'text': system}]},
            'contents': [{'role': 'user', 'parts': [{'text': prompt}]}],
            'generationConfig': {'responseMimeType': 'application/json', 'responseJsonSchema': _SCHEMA,
                                 'thinkingConfig': {'thinkingLevel': 'MINIMAL'}},
        }, timeout=8)
        usage.update(response.get('usageMetadata') or {})
    parts = response['candidates'][0]['content']['parts']
    return _parse(''.join(p['text'] for p in parts if 'text' in p and not p.get('thought')))


def _claude(system: str, prompt: str) -> dict:
    from .providers import ClaudeProvider
    provider = ClaudeProvider(model=os.environ.get('CLAUDE_DIALOG_MODEL', 'claude-haiku-5-5'), timeout=25)
    return _parse(provider.respond(prompt, system_prompt=system))
