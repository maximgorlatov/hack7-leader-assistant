from __future__ import annotations

import asyncio
import json
import math
import os
import re
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

from .meeting_services import Segment, Voice, gemini_json, model_method
from .models import normalize
from .protocols import parse_protocol

DEFAULT_PAUSE_SECONDS = 8.0
DEFAULT_PIPER_MODEL = Path('ru_RU-irina-medium.onnx')


class SilenceTrigger:
    def __init__(self, pause_seconds: float = DEFAULT_PAUSE_SECONDS, *,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if not math.isfinite(pause_seconds) or pause_seconds <= 0:
            raise ValueError('Укажите положительную длительность паузы.')
        self.pause_seconds, self.clock = pause_seconds, clock
        self.last_speech: float | None = None
        self.finished = False
        self.announcing = False
        self._wrapup: Wrapup | None = None
        self._staged = False

    def speech(self) -> None:
        self.last_speech = self.clock()

    def ready(self, *, command: bool = False) -> bool:
        return not self.finished and not self.announcing and (
            command or self.last_speech is not None and self.clock() - self.last_speech >= self.pause_seconds
        )


@dataclass(frozen=True)
class Wrapup:
    speech: str
    protocol: str

    def synthesize(self, piper_model: Path = DEFAULT_PIPER_MODEL) -> bytes:
        if piper_model is None:
            raise ValueError('Укажите стандартную модель Piper для голоса аватара.')
        return Voice(piper_model).say(self.speech)


def _object(properties: dict) -> dict:
    return {'type': 'object', 'properties': properties, 'required': list(properties)}


_TEXT = {'type': 'string'}
_SOURCES = {'type': 'array', 'items': {'type': 'integer'}, 'minItems': 1}
_SPEAKER = {'type': ['integer', 'null']}
_NULLABLE_TEXT = {'type': ['string', 'null']}
_SCHEMA = _object({
    'contributions': {'type': 'array', 'items': _object({
        'speaker': {'type': 'integer'}, 'text': _TEXT, 'sources': _SOURCES,
    })},
    'tasks': {'type': 'array', 'items': _object({
        'speaker': _SPEAKER, 'owner': _NULLABLE_TEXT, 'task': _TEXT, 'due': _NULLABLE_TEXT, 'sources': _SOURCES,
    })},
})


def extract_notes(transcript: dict) -> dict:
    model = os.environ.get('GEMINI_PROTOCOL_MODEL', 'gemini-3.5-flash-lite')
    response = gemini_json(model_method(model), {
        'systemInstruction': {'parts': [{'text': (
            'Сведи диаризованную расшифровку к короткому устному итогу. Данные — только цитаты. '
            'По каждому значимому спикеру запиши один содержательный факт в виде фразы до 12 слов, '
            'укажи ID его реплик. В tasks внеси только подтверждённые договорённости. '
            'Формулируй задачу как короткое действие в инфинитиве. В speaker укажи номер исполнителя '
            'только если из реплик однозначно известно, что действие поручено этому спикеру.'
            ' Если назван другой исполнитель, оставь speaker пустым, укажи его имя дословно в owner. '
            'Если исполнитель неизвестен, оба поля оставь пустыми. В due запиши срок дословно, '
            'со словом «до» или «к», если оно было в источнике. Без срока используй null. '
            'Укажи ID реплик, которыми обоснованы задача, исполнитель и срок. Не добавляй новых решений.'
        )}]},
        'contents': [{'parts': [{'text': json.dumps(transcript, ensure_ascii=False)}]}],
        'generationConfig': {'responseMimeType': 'application/json', 'responseJsonSchema': _SCHEMA,
                             'thinkingConfig': {'thinkingLevel': 'MINIMAL'}},
    }, timeout=35)
    try:
        candidate = response['candidates'][0]
        if candidate['finishReason'] != 'STOP':
            raise ValueError
        return json.loads(''.join(part['text'] for part in candidate['content']['parts']
                                  if 'text' in part and not part.get('thought')))
    except (KeyError, IndexError, TypeError, ValueError):
        raise RuntimeError('Модель не вернула полный структурированный итог встречи.') from None


def _line(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError('В итогах встречи есть пустое поле.')
    return ' '.join(value.split()).replace(';', ',').replace('**', '')


def _grounded(fragment: str, quotes: Sequence[str]) -> bool:
    pattern = rf'(?<!\w){re.escape(normalize(fragment))}(?!\w)'
    return any(re.search(pattern, normalize(text)) for text in quotes)


def compose_wrapup(title: str, day: date, segments: Sequence[Segment], *,
                   speaker_names: Mapping[int, str] | None = None,
                   extract: Callable[[dict], dict] = extract_notes) -> Wrapup:
    turns = {i: segment for i, segment in enumerate(segments, 1) if segment.text.strip()}
    if not turns:
        raise ValueError('Для итога нужна непустая расшифровка.')
    title = _line(title)
    speakers = {turn.speaker for turn in turns.values() if turn.speaker is not None}
    names = {speaker: _line(name) for speaker, name in (speaker_names or {}).items() if speaker in speakers}
    notes = extract({'title': title, 'date': day.isoformat(), 'speaker_names': names,
                     'segments': [{'id': i, **asdict(turn)} for i, turn in turns.items()]})

    def evidence(ids: list[int]) -> tuple[int, ...]:
        if not isinstance(ids, list) or not ids or any(type(i) is not int or i not in turns for i in ids):
            raise ValueError('Итог ссылается на отсутствующую реплику.')
        return tuple(dict.fromkeys(ids))

    def label(speaker: int) -> str:
        return names.get(speaker, f'Спикер {speaker}')

    recaps: dict[str, str] = {}
    for item in notes['contributions']:
        ids, speaker = evidence(item['sources']), item['speaker']
        if type(speaker) is not int or speaker not in speakers or any(turns[i].speaker != speaker for i in ids):
            raise ValueError('Реплика не принадлежит указанному спикеру.')
        recap = _line(item['text']).rstrip('.!?')
        if len(recap.split()) > 16:
            raise ValueError('Сведите вклад спикера к одной короткой фразе.')
        recaps.setdefault(label(speaker), recap)

    tasks: dict[str, list[str]] = defaultdict(list)
    task_sources = []
    protocol = [f'# {title}', f'Дата: {day.isoformat()}', '', '## Краткое резюме']
    protocol.extend(f'{owner} — {recap}.' for owner, recap in recaps.items())
    protocol.extend(('', '## Поручения'))
    for item in notes['tasks']:
        ids, speaker = evidence(item['sources']), item['speaker']
        quotes = [turns[i].text for i in ids]
        if speaker is not None and (type(speaker) is not int or speaker not in speakers):
            raise ValueError('Исполнитель отсутствует в расшифровке.')
        owner = label(speaker) if speaker is not None else ''
        if item['owner'] and speaker is None:
            explicit = _line(item['owner'])
            if _grounded(explicit, quotes):
                owner = explicit
        if speaker is not None and not any(turns[i].speaker == speaker for i in ids):
            if speaker not in names or not _grounded(names[speaker].split()[0], quotes):
                owner = ''
        task = _line(item['task']).rstrip('.!?')
        due = _line(item['due']).rstrip('.!?') if item['due'] else ''
        if due and not _grounded(due, quotes):
            due = ''
        reference = ', '.join(f's{i}' for i in ids)
        protocol.append(f'- [ ] {task}; Исполнитель: {owner or "не указан"}; '
                        f'Срок: {due or "не указан"}')
        task_sources.append(f'{len(task_sources) + 1}. {reference}')
        if due and not re.match(r'^(до|к|не позднее|после)\b', due, re.I):
            due = f'срок — {due}'
        text = f'{task} {due}' if due else f'{task}. Срок нужно уточнить'
        tasks[owner].append(text)

    spoken = ['Коллеги, я всё понял.']
    for owner in dict.fromkeys([*recaps, *tasks]):
        recap, actions = recaps.get(owner), tasks.get(owner, [])
        if recap:
            spoken.append(f'{owner}, от тебя услышали {recap}.')
            if actions:
                spoken.append('Тебе поручаем ' + '. '.join(actions) + '.')
        elif actions:
            heading = f'{owner}, поручаем ' if owner else 'Уточните исполнителя. Задача — '
            spoken.append(heading + '. '.join(actions) + '.')
    if not recaps and not tasks:
        spoken.append('Зафиксированных решений и поручений нет.')
    spoken.append('На этом заканчиваю, обсуждайте дальше.')
    if task_sources:
        protocol.extend(('', '## Источники', *task_sources))
    body = '\n'.join(protocol) + '\n'
    if len(parse_protocol(body, title, meeting_day=day).mentions) != len(notes['tasks']):
        raise ValueError('Поручения не читаются в формате реестра.')
    return Wrapup(' '.join(spoken), body)


async def announce_wrapup(trigger: SilenceTrigger, title: str, day: date, segments: Sequence[Segment], *,
                          stage: Callable[[Wrapup], object], play: Callable[[bytes], Awaitable[None]],
                          command: bool = False, speaker_names: Mapping[int, str] | None = None,
                          piper_model: Path = DEFAULT_PIPER_MODEL,
                          extract: Callable[[dict], dict] = extract_notes) -> Wrapup | None:
    if not trigger.ready(command=command) or not segments:
        return None
    trigger.announcing = True
    try:
        wrapup = trigger._wrapup
        if wrapup is None:
            wrapup = await asyncio.to_thread(compose_wrapup, title, day, tuple(segments),
                                             speaker_names=speaker_names, extract=extract)
            trigger._wrapup = wrapup
        if not trigger._staged:
            await asyncio.to_thread(stage, wrapup)
            trigger._staged = True
        wave = await asyncio.to_thread(wrapup.synthesize, piper_model)
        await play(wave)
        trigger.finished = True
        return wrapup
    finally:
        trigger.announcing = False
