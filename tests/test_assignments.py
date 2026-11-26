from dataclasses import replace
from datetime import date

import pytest

from assistant.embeddings import EmbeddingError, HashEmbeddings
from assistant.models import DATASET, DEFAULT_PROFILE
from assistant.morning import build_plan, render_telegram_html
from assistant.profile import load_profile
from assistant.protocols import PROTOCOLS, parse_protocol, read_protocols
from assistant.registry import Registry

DAY = date(2026, 12, 8)


class SemanticStub:
    name = 'semantic-stub'

    def __init__(self):
        self.kinds = []

    def embed(self, texts, kind):
        self.kinds.append(kind)
        return [(1.0, 0.0) for _ in texts]


def meeting(file, day, *actions):
    return parse_protocol(f'Синк\nДата: {day}\n## Поручения\n' + '\n'.join(actions), file)


def test_extraction_preserves_dates_status_owners_and_source():
    protocol = parse_protocol("""# Планёрка
> Дата: 2026-12-08 10:00
## Поручения
- [ ] Анна: Проверить метрики по отчёту от 01.12.2026 до 10.12.2026.
- [x] Ивану подготовить схему до конца месяца.
- [ ] Собрать данные; срок: к следующей встрече
- [ ] [Укажите ещё]
- [ ] Проверить файл, выпущенный 05.12.2026.
## Работа
- **Задача:** Автоматически создавать сделки.
## Нерешенные вопросы
### Приложение
- [ ] Вымышленное предложение.
""", 'source.txt')
    first, closed, undated, reference, automated = protocol.mentions
    assert (first.source.file, first.source.date, first.source.locator) == ('source.txt', '2026-12-08', 'L4')
    assert first.due == date(2026, 12, 10) and first.owner == 'Анна'
    assert closed.completed and closed.day == DAY and closed.due == date(2026, 12, 31)
    assert closed.owner == 'Ивану'
    assert undated.due is None and undated.due_note == 'к следующей встрече'
    assert reference.due is None and reference.due_note is None
    assert automated.owner is None


def test_semantic_recurrence_dedup_and_profile_isolation(tmp_path):
    database = tmp_path / 'registry.sqlite3'
    profile = load_profile(DEFAULT_PROFILE)
    vectors = SemanticStub()
    first = meeting('first.txt', '2026-12-01',
                    '- [ ] Анна: Подготовить итоговый отчёт по прогнозу продаж; срок: 2026-12-15',
                    '- [ ] Анна: Подготовить итоговый отчёт по прогнозу продаж; срок: 2026-12-15')
    followup = meeting('next.txt', '2026-12-08',
                       '- [ ] Анна: Составить отчёт с итоговым прогнозом продаж',
                       '- [ ] Иван: Составить отчёт с итоговым прогнозом продаж')
    with Registry(database, profile, vectors) as registry:
        task_id, = registry.approve(first)
        assert registry.approve(first) == (task_id,)
        assert registry.approve(followup)[0] == task_id
        assert 'query' in vectors.kinds and 'doc' in vectors.kinds
        first_task, other = registry.assignments()
        assert len(first_task.mentions) == 3 and first_task.meeting_count == 2
        assert first_task.deadline[0] == date(2026, 12, 15)
        assert other.owner == 'Иван' and other.meeting_count == 1
        assert registry.assignments(date(2026, 12, 1))[0].meeting_count == 1
        plan = build_plan(DAY, profile, DATASET / 'calendar.ics', DATASET / 'tasks.csv', [],
                          assignments=registry.assignments(DAY))
        assert plan.recurring == (first_task,)
        assert '🔁 Повторно всплывают' in render_telegram_html(plan)[0]
        assert '2 встречи · до 15 дек' in render_telegram_html(plan)[0]
    with Registry(database, replace(profile, id='other'), vectors) as other_registry:
        assert not other_registry.assignments()
        with pytest.raises(ValueError, match='отсутствующее'):
            other_registry.approve(followup, links={'L4': task_id})


def test_dates_notification_retries_and_closure(tmp_path):
    database = tmp_path / 'registry.sqlite3'
    profile = load_profile(DEFAULT_PROFILE)
    source = meeting('protocol.txt', DAY,
                     '- [ ] Анна: Сверить данные прогноза; срок: 2026-12-11',
                     '- [ ] Speaker 3: Уточнить маршрут согласования')
    with Registry(database, profile, HashEmbeddings()) as registry:
        with pytest.raises(ValueError, match='утвердите'):
            registry.dispatch(source.file, DAY)
        task_id, _ = registry.approve(source)
        assert [notice.kind for notice in registry.dispatch(source.file, DAY)] == ['assignment', 'assign_owner']
        assert registry.remind(DAY) == ()
        assert [(note.kind, note.recipient) for note in registry.remind(date(2026, 12, 9))] == [
            ('due_soon', 'Анна')
        ]
    with Registry(database, profile, HashEmbeddings()) as registry:
        assert registry.dispatch(source.file, DAY) == ()
        assert registry.remind(date(2026, 12, 10)) == ()
        assert registry.remind(date(2026, 12, 11)) == ()
        assert [(note.kind, note.recipient) for note in registry.remind(date(2026, 12, 12))] == [
            ('overdue', profile.name)
        ]
        assert registry.remind(date(2026, 12, 13)) == ()
        registry.close(task_id, date(2026, 12, 12))
        assert registry.assignments(date(2026, 12, 11))[0].active
        assert not registry.assignments(date(2026, 12, 12))[0].active
        assert len(registry.outbox()) == 4


def test_approval_rolls_back_if_embedding_fails():
    class BrokenStub(SemanticStub):
        def embed(self, texts, kind):
            raise EmbeddingError('сбой')

    first = meeting('first.txt', '2026-12-01', '- [ ] Анна: Подготовить итоговый отчёт по продажам')
    later = meeting('later.txt', '2026-12-08',
                    '- [ ] Дмитрий: Проверить лицензии',
                    '- [ ] Анна: Составить итоговый отчёт о продажах')
    with Registry(':memory:', load_profile(DEFAULT_PROFILE), BrokenStub()) as registry:
        registry.approve(first)
        with pytest.raises(EmbeddingError):
            registry.approve(later)
        assert len(registry.assignments()) == 1
        with pytest.raises(ValueError, match='утвердите'):
            registry.dispatch(later.file, DAY)
        with pytest.raises(ValueError, match='другой версии'):
            registry.approve(replace(first, title='изменён'))


def test_real_protocols_expose_crm_link_for_review():
    protocols = read_protocols(PROTOCOLS, year=2026)
    assert len(protocols) == 5
    with Registry(':memory:', load_profile(DEFAULT_PROFILE), HashEmbeddings()) as registry:
        for item in protocols:
            registry.approve(item)
        tasks = {task.id: task for task in registry.assignments()}
        assert len(tasks) == 44
        assert any(
            ('Уточнить у Ивана статус' in tasks[review.task_id].title
             and 'заказов из 1С' in tasks[review.candidate_id].title)
            for review in registry.reviews()
        )
        assert all(task.meeting_count == 1 for task in tasks.values())


def test_low_confidence_match_can_be_confirmed_before_approval():
    profile = load_profile(DEFAULT_PROFILE)
    first = meeting('first.txt', '2026-12-01',
                    '- [ ] Анна: Подготовить итоговый отчёт по продажам',
                    '- [ ] Анна: Подготовить сводный отчёт по продажам')
    followup = meeting('next.txt', '2026-12-08',
                       '- [ ] Анна: Составить отчёт по продажам')
    with Registry(':memory:', profile, SemanticStub()) as review:
        review.approve(first)
        other_id, = review.approve(followup)
        assert len(review.reviews()) == 2
        assert all(result.task_id == other_id for result in review.reviews())
        assert all(task.meeting_count == 1 for task in review.assignments())
    with Registry(':memory:', profile, SemanticStub()) as registry:
        task_id, _ = registry.approve(first)
        assert registry.approve(followup, links={'L4': task_id}) == (task_id,)
        assert registry.assignments()[0].meeting_count == 2
