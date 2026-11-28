import re
from dataclasses import replace
from datetime import date
from pathlib import Path
from xml.etree.ElementTree import fromstring

from assistant.models import Organization, read_inbox
from assistant.morning import MorningPlan, build_plan, render_telegram_html
from assistant.profile import load_profile
from assistant.providers import StubProvider
from assistant.triage import Triage

ROOT = Path(__file__).resolve().parents[1]


def test_morning_respects_cutoff_and_resolved_decisions(customer_dataset):
    profile = load_profile(ROOT / 'profiles/ivan_petrov.yaml')
    organization = Organization.load(customer_dataset / 'org_structure.csv')
    triage = Triage(profile, organization, StubProvider())
    triaged = [(email, triage.classify(email)) for email in read_inbox(customer_dataset / 'inbox.csv')]

    first = build_plan(date(2026, 12, 7), profile, customer_dataset / 'calendar.ics', customer_dataset / 'tasks.csv', triaged)
    assert not first.approvals  # Самое раннее письмо пришло позже плана на 08:30.
    assert any(event.title == 'Стратегия направления' for event in first.protected)
    assert len(first.overdue) == 2

    later = build_plan(date(2026, 12, 8), profile, customer_dataset / 'calendar.ics', customer_dataset / 'tasks.csv', triaged,
                       resolved={'m001'})
    assert 'm001' not in {email.id for email, _ in later.approvals}
    assert 'm005' in {email.id for email, _ in later.approvals}
    assert any(event.title.startswith('1:1') for event in later.protected)
    assert any(event.title == 'Планёрка направления' for event in later.meetings)

    html, = render_telegram_html(later)
    assert html.startswith('☀️ <b>План на вторник, 8 декабря</b>')
    assert 'Тезисы к совету директоров · до 26 дек' in html
    assert '1 дек, просрочено на 7 дн' in html
    assert '<b>Перераспределение бюджета Q1</b> — Наталья Павлова,' in html
    assert 'перенос 600 тыс. ₽' in html and '·×3' in html
    assert '🔁 Повторно всплывают' not in html
    assert not re.search(r'\bm0\d\d\b|\b\d{4}-\d\d-\d\d\b', html)


def test_empty_morning_plan_has_only_title_and_summary():
    plan = MorningPlan(date(2025, 12, 8), 'Иван', (), (), (), (), ())
    assert render_telegram_html(plan) == (
        '☀️ <b>План на понедельник, 8 декабря</b>\nНа сегодня всё спокойно.',
    )


def test_morning_html_shows_conflicts_escapes_data_and_splits_message(tmp_path):
    profile = load_profile(ROOT / 'profiles/ivan_petrov.yaml')
    profile = replace(profile, name='Иван <Петров> & компания')
    calendar = tmp_path / 'calendar.ics'
    calendar.write_text('''BEGIN:VCALENDAR
BEGIN:VEVENT
DTSTART:20261207T063000Z
DTEND:20261207T073000Z
SUMMARY:Синк <ИТ> & команда
CATEGORIES:операционная
END:VEVENT
END:VCALENDAR
''', encoding='utf-8')
    tasks = tmp_path / 'tasks.csv'
    tasks.write_text('task,owner,due,status\n' + 200 * 'Отчёт & справка,Анна,2026-12-01,в работе\n'
                     + 'Завершённая,Анна,2026-12-01,выполнена\n'
                     + 'Будущая,Анна,2026-12-07,просрочена\n', encoding='utf-8')
    plan = build_plan(date(2026, 12, 7), profile, calendar, tasks, [])
    messages = render_telegram_html(plan)
    assert len(plan.conflicts) == 1
    assert len(plan.overdue) == 200
    assert len(messages) > 1
    assert '<code>09:30–10:30</code> — Синк &lt;ИТ&gt; &amp; команда' in messages[0]
    assert 'пересекается с «Синк &lt;ИТ&gt; &amp; команда»' in messages[0]
    for message in messages:
        parsed = fromstring(f'<message>{message}</message>')
        assert {tag.tag for tag in parsed.iter()} <= {'message', 'b', 'i', 'code'}
        visible = ''.join(parsed.itertext())
        assert len(visible.encode('utf-16-le')) // 2 <= 4096
