import json
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from assistant.demo_data import ARCHITECTURE_MEETING, CUSTOMER_DEMO_DAY, FOLLOWUP_MEETING, demo_protocols
from assistant.service import Service
from assistant.settings import Settings
from assistant.web import create_app

TOKEN = 'results-test-token'
AUTH = {'Authorization': f'Bearer {TOKEN}'}
PROTOCOL = '/results/p01/protocols/1'
CORRECTION = '/results/p01/corrections/1'
PLAN = '/results/p01/plan'
RECIPIENTS = ('p04@company.example',)


@pytest.fixture
def stand(tmp_path, monkeypatch):
    monkeypatch.setenv('WEB_TOKEN', TOKEN)
    monkeypatch.setenv('WEB_COOKIE_SECURE', '0')
    dataset = tmp_path / 'dataset'
    dataset.mkdir()
    archive = tmp_path / 'protocols'
    archive.mkdir()
    (archive / '07-14-Summary.txt').write_text('Команда обсудила дорожную карту проекта.\n', encoding='utf-8')
    plan_path = tmp_path / 'demo_dayplan.json'
    plan_path.write_text(json.dumps({
        'day': CUSTOMER_DEMO_DAY.isoformat(),
        'items': [{'start': '10:00', 'end': '10:30', 'title': 'Согласование бюджета <Q1>', 'with': 'Иван'}],
    }), encoding='utf-8')
    monkeypatch.setattr('assistant.demo_dayplan.PATH', plan_path)
    config = Settings(profiles=Path('profiles').resolve(), state=tmp_path / 'state', dataset=dataset, demo=True)
    with TestClient(create_app(config, replay_day=CUSTOMER_DEMO_DAY)) as client:
        yield client, config, plan_path


def edited_draft(config):
    instant = datetime(2026, 11, 27, 11, 0, 4, tzinfo=ZoneInfo('Europe/Moscow'))
    service = Service(config, 'p01', clock=lambda: instant, demo_day=CUSTOMER_DEMO_DAY)
    bodies = demo_protocols(config.dataset, CUSTOMER_DEMO_DAY)
    draft = service.stage_protocol(ARCHITECTURE_MEETING, bodies[ARCHITECTURE_MEETING], instant, RECIPIENTS)
    draft, _ = service.edit_protocol(draft.id, draft.revision, 'дорожную карту => план работ')
    return service, draft, instant, bodies[FOLLOWUP_MEETING]


def test_dashboard_links_open_the_saved_protocol_correction_and_plan(stand):
    client, config, _ = stand
    service, draft, instant, body = edited_draft(config)
    service.approve_protocol(draft.id, draft.revision, deliver_calendar=False)
    next_draft = service.stage_protocol(FOLLOWUP_MEETING, body, instant, RECIPIENTS)
    next_url = f'/results/p01/protocols/{next_draft.id}'

    page = client.get('/?profile=p01', headers=AUTH).text
    assert re.findall(r'<a href="([^"]+)">Черновик протокола готов', page) == [next_url, PROTOCOL]
    assert f'href="{CORRECTION}">Сохранена правка протокола' in page
    assert f'href="{PLAN}">Утренний план на 27.11' in page
    assert 'href="/record/p01/tasks">Поручения из протоколов' in page
    assert 'Задачи руководителя из набора заказчика' in page
    assert 'href="https://disk.yandex.ru/i/w1hkacEzpFym8Q">Скачать расчёт (XLSX)' in page
    assert 'московское время' in page and 'Europe/Moscow' not in page
    feed = client.get('/dashboard?profile=p01', headers=AUTH).text
    assert all(f'href="{href}"' in feed for href in (next_url, PROTOCOL, CORRECTION, PLAN))

    # A single clock time deliberately covers multiple events. Links use their saved order.
    protocol = client.get(PROTOCOL, headers=AUTH)
    assert protocol.status_code == 200
    original, approved = protocol.text.split('<h2>Утверждённая версия</h2>')
    assert 'Команда обсудила дорожную карту проекта.' in original
    assert 'Команда обсудила план работ проекта.' in approved

    correction = client.get(CORRECTION, headers=AUTH)
    assert correction.status_code == 200
    assert re.search(r'Было</h2>\s+<pre class="result-text">дорожную карту</pre>', correction.text)
    assert re.search(r'Стало</h2>\s+<pre class="result-text">план работ</pre>', correction.text)
    assert 'Команда обсудила план работ проекта.' in correction.text
    assert f'href="{next_url}">Сверка формулировок' in correction.text

    following = client.get(next_url, headers=AUTH)
    assert following.status_code == 200
    assert 'Команда обсудила план работ проекта.' in following.text
    assert 'Утверждённая версия' not in following.text
    plan = client.get(PLAN, headers=AUTH)
    assert plan.status_code == 200
    assert '27.11.2026' in plan.text and 'Согласование бюджета &lt;Q1&gt;' in plan.text
    assert '10:00–10:30' in plan.text
    registry = client.get('/record/p01/tasks', headers=AUTH)
    assert 'Подготовить сводку по требованиям' in registry.text
    record = client.get('/record?profile=p01', headers=AUTH)
    assert 'Этот экран записывает звук из браузера. Аватар в Телемосте показан в видео.' in record.text


def test_read_only_pages_require_login_and_use_the_selected_profile(stand):
    client, config, _ = stand
    service, _, _, _ = edited_draft(config)
    saved = service.db_path.read_bytes()
    for url in (PROTOCOL, CORRECTION, PLAN):
        assert client.get(url).status_code == 401
        assert client.get(url, headers=AUTH).status_code == 200
        assert client.post(url, headers=AUTH).status_code == 405
        assert client.get(url.replace('/p01/', '/elena_savelieva/'), headers=AUTH).status_code == 404
        assert client.get(url.replace('/p01/', '/unknown/'), headers=AUTH).status_code == 404
    assert service.db_path.read_bytes() == saved
    assert not (config.state / 'elena_savelieva').exists()

    assert client.post('/login', data={'token': TOKEN}, follow_redirects=False).status_code == 303
    assert client.get(PROTOCOL).status_code == 200
    assert client.get(CORRECTION).status_code == 200
    assert client.get(PLAN).status_code == 200
    assert client.get('/results/p01/protocols/99').status_code == 404
    assert client.get('/results/p01/corrections/99').status_code == 404
    elena = client.get('/?profile=elena_savelieva').text
    assert 'подключён через веб-форму, своих данных пока нет. Поручения Ивана здесь не видны.' in elena
    assert '/results/p01/' not in elena and '/results/elena_savelieva/plan' not in elena
    assert 'href="/record/elena_savelieva/tasks">Поручения из протоколов' in elena


@pytest.mark.parametrize('following', [None, 'Сверка формулировок\nПлан работ подготовлен.'])
def test_correction_shows_no_example_without_evidence(stand, following):
    client, config, _ = stand
    service, _, instant, _ = edited_draft(config)
    if following:
        service.stage_protocol(FOLLOWUP_MEETING, following, instant, RECIPIENTS)
    page = client.get(CORRECTION, headers=AUTH)
    assert page.status_code == 200
    assert 'Правка применится к следующему протоколу' in page.text
    assert 'Фрагмент с сохранённой формулировкой' not in page.text


def test_missing_or_stale_plan_is_neither_linked_nor_created(stand):
    client, _, plan_path = stand
    plan_path.write_text('{"day": "2026-11-26", "items": [{"title": "Старый план"}]}', encoding='utf-8')
    assert client.get(PLAN, headers=AUTH).status_code == 404
    assert PLAN not in client.get('/dashboard?profile=p01', headers=AUTH).text
    plan_path.unlink()
    assert client.get(PLAN, headers=AUTH).status_code == 404
    assert not plan_path.exists()
