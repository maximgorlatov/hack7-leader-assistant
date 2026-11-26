import sqlite3
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from assistant.followup import Followup
from assistant.style import StyleProfile

MOSCOW = ZoneInfo('Europe/Moscow')


class Clock:
    now = datetime(2026, 12, 8, 14, 59, tzinfo=UTC)

    def __call__(self):
        return self.now


def test_default_deadline_reminder_then_escalation_after_delivery(tmp_path):
    clock = Clock()
    path = tmp_path / 'tracker.sqlite'
    with sqlite3.connect(path) as db:
        tracker = Followup(db, 'p01', MOSCOW, clock=clock)
        assert tracker.start('a1', 'Сверка', 'p07', 'Алексей') == datetime(2026, 12, 8, 18, tzinfo=MOSCOW)
        tracker.tick()
        assert tracker.pending() == ()

    with sqlite3.connect(path) as db:
        tracker = Followup(db, 'p01', MOSCOW, clock=clock, style=StyleProfile(address='вы'))
        clock.now += timedelta(minutes=1)
        tracker.tick()
        (reminder,) = tracker.pending()
        assert reminder.kind == 'reminder' and reminder.recipient == 'p07'
        assert 'Алексей, прошу сообщить' in reminder.text
        clock.now += timedelta(hours=4)
        tracker.tick()
        assert tracker.pending() == (reminder,)
        tracker.acknowledge(reminder.id)
        clock.now += timedelta(hours=2)
        tracker.tick()
        (escalation,) = tracker.pending()
        assert escalation.kind == 'escalation' and escalation.recipient == 'p01'
        tracker.acknowledge(escalation.id)
        clock.now += timedelta(days=3)
        tracker.tick()
        assert tracker.pending() == ()


def test_reply_suppresses_outstanding_reminder_and_schedules_next_step():
    clock = Clock()
    with sqlite3.connect(':memory:') as db:
        tracker = Followup(db, 'p01', MOSCOW, clock=clock)
        assert tracker.start('a1', 'Сверка', 'p07', 'Алексей', due=date(2026, 12, 9)).day == 9
        clock.now += timedelta(days=1, minutes=1)
        tracker.tick()
        (reminder,) = tracker.pending()
        with pytest.raises(ValueError, match='исполнителя'):
            tracker.receive('a1', 'p04', 'wrong', 'Готово')
        tracker.receive('a1', 'p07', 'r1', 'Готово, выложил таблицу.',
                        summary='Выложил таблицу', next_step='Проверить таблицу.')
        tracker.receive('a1', 'p07', 'r1', 'Дублированная доставка')
        (response,) = tracker.pending()
        assert response.kind == 'reply' and response.recipient == 'p01'
        assert response.text == '«Сверка». Ответ от Алексей: Выложил таблицу\nСледующий шаг — Проверить таблицу.'
        tracker.acknowledge(reminder.id)
        clock.now += timedelta(days=7)
        tracker.tick()
        assert tracker.pending() == (response,)
