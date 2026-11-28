import json
import sys
from datetime import date

from assistant.day import run_day
from assistant.embeddings import HashEmbeddings
from assistant.metrics import main
from assistant.models import DEFAULT_PROFILE
from assistant.profile import load_profile
from assistant.protocols import parse_protocol
from assistant.registry import Registry

SNAPSHOT_DAY = date(2026, 12, 8)


def test_metrics_cli_prints_and_exports_real_dataset(customer_dataset, tmp_path, monkeypatch, capsys):
    output = tmp_path / 'panel.json'
    monkeypatch.setattr('assistant.metrics.moscow_today', lambda: date(2026, 11, 27))
    monkeypatch.setattr(sys, 'argv', ['assistant.metrics', '--dataset', str(customer_dataset),
                                    '--protocols', str(customer_dataset.parent / 'protocols'),
                                    '--json', str(output)])
    assert main() == 0
    result = json.loads(output.read_text(encoding='utf-8'))
    assert result['unread_mail']['before'] == 80 and result['unread_mail']['after'] == 40
    morning = result['morning_open_questions']
    assert (morning['before'], morning['after'], morning['mail_decision_topics']) == (12, 4, 5)
    assert morning['team_overdue_ids'] == ['t003', 't005']
    assert morning['with_mail_topics'] == 9
    assert result['first_meeting_closure']['before']['percent'] is None
    assert result['first_meeting_closure']['before']['closed'] == 0
    assert result['first_meeting_closure']['after'] is None
    assert 'нет данных (0 закрыто)' in capsys.readouterr().out


def test_video_day_runs_all_stages_with_simulated_closure(customer_dataset):
    out, metrics = run_day(customer_dataset, load_profile(DEFAULT_PROFILE), SNAPSHOT_DAY)
    stages = ['08:30 · Утренний план', '09:00 · Разбор почты', '11:00 · Встреча',
              '11:15 · Руководитель утвердил', '11:16 · Рассылка', '16:00 · Контроль сроков',
              '17:00 · Метрики']
    positions = [out.index(stage) for stage in stages]
    assert positions == sorted(positions)
    assert 'встреч 2' in out and 'встреч 3' in out
    assert 'Иван Петров · Просрочено' in out and 'Мария Лебедева · Проверьте исполнение' in out
    assert '15 000 ₽ утверждён' in out
    assert metrics['first_meeting_closure']['before']['percent'] == 0
    assert metrics['first_meeting_closure']['after']['percent'] == 50


def test_metrics_compares_persisted_closures_on_two_dates(tmp_path, monkeypatch, org_dataset):
    database = tmp_path / 'registry.sqlite3'
    output = tmp_path / 'panel.json'
    profile = load_profile(DEFAULT_PROFILE)
    protocol = parse_protocol('Планёрка\nДата: 2026-12-07\n- [ ] Анна: Подготовить отчёт', 'source.txt')
    with Registry(database, profile, HashEmbeddings()) as registry:
        task_id, = registry.approve(protocol)
        registry.close(task_id, date(2026, 12, 8))
    monkeypatch.setattr(sys, 'argv', ['assistant.metrics', '--dataset', str(org_dataset), '--registry', str(database),
                                    '--before-date', '2026-12-07', '--today', '2026-12-08',
                                    '--json', str(output)])
    assert main() == 0
    closure = json.loads(output.read_text(encoding='utf-8'))['first_meeting_closure']
    assert closure['before']['closed'] == 0
    assert closure['after']['percent'] == 100
