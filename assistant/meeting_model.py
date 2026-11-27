"""Structured model calls shared by the three meeting steps."""
from __future__ import annotations

import json
from collections.abc import Callable

from .meeting_services import gemini_json, model_method
from .model_usage import model_call
from .providers import claude_provider
from .settings import Settings


def meeting_json(system: str, prompt: str, schema: dict, *, settings: dict | None, step: str,
                 gemini_model_key: str = 'GEMINI_PROTOCOL_MODEL', timeout: int = 60, retry: bool = False,
                 validate: Callable[[dict], object] | None = None) -> dict:
    config = Settings().env() if settings is None else settings
    backup = config.get('MEETING_MODEL_PROVIDER') or 'claude'
    if backup not in ('claude', 'gemini'):
        raise ValueError('MEETING_MODEL_PROVIDER: claude или gemini.')

    def checked(data: dict) -> dict:
        if validate is not None:
            validate(data)
        return data

    claude = claude_provider(config, timeout=timeout)
    try:
        return checked(claude.respond_json(prompt, system_prompt=system, schema=schema))
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as exc:
        if not (retry or backup == 'gemini'):
            raise RuntimeError(f'{step}. {exc}') from None

    system += '\nВерни полный ответ со всеми обязательными полями схемы.'
    try:
        if backup == 'gemini':
            model = config.get(gemini_model_key) or 'gemini-3.5-flash-lite'
            return checked(_gemini(system, prompt, schema, model, timeout=timeout))
        return checked(claude.respond_json(prompt, system_prompt=system, schema=schema))
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f'{step} после повторного запроса. {exc}') from None


def _gemini(system: str, prompt: str, schema: dict, model: str, *, timeout: int) -> dict:
    with model_call('gemini', model) as usage:
        response = gemini_json(model_method(model), {
            'systemInstruction': {'parts': [{'text': system}]},
            'contents': [{'parts': [{'text': prompt}]}],
            'generationConfig': {'responseMimeType': 'application/json', 'responseJsonSchema': schema,
                                 'thinkingConfig': {'thinkingLevel': 'MINIMAL'}},
        }, timeout=timeout)
        usage.update(response.get('usageMetadata') or {})
    candidates = response.get('candidates') or []
    if not candidates or candidates[0].get('finishReason') != 'STOP':
        raise ValueError('Модель вернула неполный ответ.')
    parts = candidates[0]['content']['parts']
    data = json.loads(''.join(part['text'] for part in parts if 'text' in part and not part.get('thought')))
    if not isinstance(data, dict) or set(data) != set(schema['required']):
        raise ValueError('В ответе отсутствуют обязательные поля.')
    return data
