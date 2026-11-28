"""Обходчик кнопок: открывает все экраны демо и нажимает каждую кнопку, что нарисовал бот.

Проверяет главное для показа жюри: ни одна кнопка не приводит к «Действие прервалось» и к ошибке в журнале.
Всё офлайн: Telegram подменён, почта уходит в папку outbox, модель — правила.
"""
from __future__ import annotations

import logging
from dataclasses import replace
from unittest.mock import AsyncMock

from telegram.request import HTTPXRequest

from assistant import bot as telegram
from assistant.service import Service
from assistant.settings import DEMO_DATASET
from test_integrations import run_async
from test_leader_day import FakeTelegram, config  # noqa: F401 — фикстура

SCREENS = ((3, '/reset_mail_demo'), (2, '/plan'), (5, '/tasks'), (6, '/hours'), (2, '/protect'),
           (6, '/brief p03'), (4, '/protocol'))
FAILURE = 'Действие прервалось'


def test_every_button_on_every_screen_answers(config, monkeypatch, caplog):  # noqa: F811
    settings = replace(config, dataset=DEMO_DATASET, demo=True, mail_matrix=True)
    service = Service(settings, 'p01')
    service.stage_protocol('button-crawl', '# Сверка\nОбсудили план испытаний.', service.clock(),
                           ('p04@company.example',))
    fake = FakeTelegram()

    async def request(_, *args, **kwargs):
        return await fake.request(*args, **kwargs)

    monkeypatch.setattr(HTTPXRequest, 'do_request', request)
    pressed: list[str] = []

    async def scenario():
        async with telegram.build_application(settings, AsyncMock()) as app:
            for thread, command in SCREENS:
                await fake.say(app, thread, command)
            seen = set()
            for _ in range(6):
                fresh = [(message_id, item['callback_data'])
                         for message_id, message in list(fake.messages.items())
                         for row in message.get('reply_markup', {}).get('inline_keyboard', ())
                         for item in row if item.get('callback_data')]
                fresh = [pair for pair in fresh if pair not in seen]
                if not fresh:
                    break
                for message_id, data in fresh:
                    seen.add((message_id, data))
                    # Кнопка могла исчезнуть: сообщение перерисовали или удалили после прошлого нажатия.
                    if (message_id not in fake.messages or len(pressed) >= 400
                            or fake.button(fake.messages[message_id], data) != data):
                        continue
                    await fake.press(app, fake.messages[message_id], data)
                    pressed.append(data)

    with caplog.at_level(logging.ERROR):
        run_async(scenario())
    kinds = {data.split(':')[0] + ':' + data.split(':')[1] for data in pressed}
    broken = [message['text'][:120] for message in fake.messages.values() if FAILURE in message.get('text', '')]
    errors = [record.getMessage()[:200] for record in caplog.records if record.levelno >= logging.ERROR]
    assert not broken, broken
    assert not errors, errors
    assert len(kinds) >= 8, sorted(kinds)
    print('нажато', len(pressed), sorted(kinds))
