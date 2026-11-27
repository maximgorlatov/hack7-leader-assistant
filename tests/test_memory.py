import base64
import csv
import io
import json
import struct
from datetime import date

import pytest

from assistant import memory as memory_module
from assistant.embeddings import ENDPOINT, EmbeddingError, HashEmbeddings, LocalEmbeddings
from assistant.memory import Memory


def write_csv(path, columns, rows):
    with path.open('w', encoding='utf-8', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(columns.split(','))
        writer.writerows(rows)


def corpus(root, marker):
    dataset = root / 'dataset'
    protocols = root / 'protocols'
    dataset.mkdir(parents=True)
    protocols.mkdir()

    write_csv(dataset / 'org_structure.csv', 'id,name,position,role_for_leader,reports_to', [
        ('p06', 'Мария Лебедева', 'Сервис', 'подчинённый', 'p01')])
    write_csv(dataset / 'inbox.csv', 'id,received,from_name,from_email,sender_role,to,subject,body,category', [
        ('m1', '2026-04-23T12:00:00', 'Мария Лебедева', 'p06@company.example', 'подчинённый',
         'p01@company.example', marker, 'Обновление для команды', 'статус'),
        ('m2', '2026-04-24T12:00:00', 'Коллега', 'another@example.org', 'коллега', 'p06@company.example',
         'Новый статус', 'Заметка для сервиса', 'статус'),
    ])
    write_csv(dataset / 'tasks.csv', 'id,task,owner,due,status,source', [
        ('t1', f'Проверить {marker}', 'Мария Лебедева', '2026-04-12', 'в работе', '1:1'),
        ('t2', 'Проверить срок', 'Мария Лебедева', '2026-04-27', 'просрочена', 'почта'),
        ('t3', 'Завершённая задача', 'p06', '', 'выполнена', '1:1'),
        ('t4', 'Чужое поручение', 'Чужой Сотрудник', '2026-04-09', 'в работе', 'почта'),
    ])

    earlier = protocols / '04-08 Синхронизация'
    later = protocols / '04-23 Синхронизация'
    earlier.with_name(earlier.name + '-Summary.txt').write_text(
        'Синхронизация\n## Поручения\n- [ ] Ранее обсуждали согласование.\n', encoding='utf-8')
    later.with_name(later.name + '-Summary.txt').write_text(
        '# Синхронизация\n> Дата: 2026-04-23\n## Дальнейшие шаги\n- [x] Завершено.\n'
        f'- [ ] Мария Лебедева проверяет {marker}.\n- [ ] [Вставьте ещё]\n'
        '## Открытые вопросы\n> 1. Кто согласует сроки?\n',
        encoding='utf-8')
    later.with_name(later.name + '-transcript.txt').write_text(
        f'00:00:01\nМария Лебедева: обсуждаем {marker}.\n', encoding='utf-8')
    return dataset, protocols


def test_memory_search_questions_brief_and_profile_isolation(tmp_path):
    main = corpus(tmp_path / 'one', 'Квантовый катализ')
    other = corpus(tmp_path / 'two', 'Таблицы поставщиков')
    db = tmp_path / 'memory.sqlite'
    with Memory(db, HashEmbeddings()) as memory:
        assert memory.index('profile-a', *main, protocol_year=2026) == {
            'summary': 6, 'transcript': 1, 'email': 2, 'task': 4,
        }
        memory.index('profile-b', *other, protocol_year=2026)

    with Memory(db, HashEmbeddings()) as memory:
        hits = memory.search('profile-a', 'Квантовый катализ', 4)
        assert len(hits) == 4
        assert 'Квантовый катализ' in hits[0].source.fragment
        assert {hit.source.kind for hit in hits} == {'summary', 'transcript', 'email', 'task'}
        assert all('one' in hit.source.file for hit in hits)
        assert hits == sorted(hits, key=lambda hit: hit.score, reverse=True)
        assert memory.search('missing', 'катализ') == memory.search('profile-a', '', 4) == []
        assert memory.search('profile-a', '!!!') == []
        assert memory.search('profile-a', 'катализ', 0) == []
        with pytest.raises(ValueError, match='неотрицательным'):
            memory.search('profile-a', 'катализ', -1)

        view = memory.for_profile('profile-a')
        questions = view.prep_questions('синхронизация', before=date(2026, 4, 24))
        assert [question.kind for question in questions] == ['task', 'open']
        assert [question.source.locator for question in questions] == ['L5', 'L8']
        assert all(question.source.date == '2026-04-23' for question in questions)
        assert 'Квантовый катализ' in questions[0].question
        assert all(question.source.file.endswith('Summary.txt') for question in questions)
        assert view.prep_questions('другая встреча') == []
        earlier, = view.prep_questions('синхронизация', before=date(2026, 4, 23))
        assert earlier.source.date == '2026-04-08'
        assert 'Ранее обсуждали' in earlier.question

        brief = view.one_on_one_brief('p06', today=date(2026, 4, 24))
        assert brief.person == 'Мария Лебедева'
        assert [task.id for task in brief.tasks] == ['t1', 't2', 't3']
        assert brief.tasks[-1].due is None
        assert [task.id for task in brief.overdue] == ['t1', 't2']
        assert {source.kind for source in brief.protocol_mentions} == {'summary', 'transcript'}
        assert [source.locator for source in brief.email_mentions] == ['m2', 'm1']
        assert all(task.source.file.endswith('tasks.csv') for task in brief.tasks)
        earlier_brief = view.one_on_one_brief('Мария Лебедева', today=date(2026, 4, 23))
        assert [source.locator for source in earlier_brief.email_mentions] == ['m1']

        assert not memory.for_profile('missing').one_on_one_brief('p06').tasks
        second_view = memory.for_profile('profile-b')
        assert 'Таблицы поставщиков' in second_view.prep_questions('синхронизация', before=date(2026, 4, 24))[0].question
        assert 'Таблицы поставщиков' in second_view.one_on_one_brief('p06', today=date(2026, 4, 24)).tasks[0].title
        assert all('two' in hit.source.file for hit in memory.search('profile-b', 'Квантовый катализ'))
        memory.index('profile-a', *other)
        assert all('two' in hit.source.file for hit in memory.search('profile-a', 'поставщики'))
        assert len(memory.search('profile-b', 'поставщики', 20)) == 13


def test_atomic_reindex_on_embedding_failure_and_provider_mismatch(tmp_path, monkeypatch):
    original = corpus(tmp_path / 'first', 'Изначальный проект')
    new = corpus(tmp_path / 'second', 'Другой проект')
    db = tmp_path / 'db.sqlite'
    with Memory(db, HashEmbeddings()) as memory:
        memory.index('p01', *original)

    class Broken(HashEmbeddings):
        calls = 0

        def embed(self, texts, kind):
            self.calls += 1
            return [(1.0,)] if self.calls == 1 else [(1.0, 0.0)]

    monkeypatch.setattr(memory_module, '_BATCH_SIZE', 1)
    with Memory(db, Broken()) as memory:
        with pytest.raises(EmbeddingError, match='изменилась'):
            memory.index('p01', *new)
        brief = memory.for_profile('p01').one_on_one_brief('p06', today=date(2026, 4, 24))
        assert brief.protocol_mentions
        assert all('first' in source.file for source in brief.protocol_mentions)
    with Memory(db, HashEmbeddings(128)) as memory:
        with pytest.raises(EmbeddingError, match='переиндексировать'):
            memory.search('p01', 'проект')
    with Memory(db, HashEmbeddings()) as memory:
        assert 'Изначальный проект' in memory.search('p01', 'Изначальный проект', 1)[0].source.fragment


@pytest.mark.parametrize('kind', ['doc', 'query'])
def test_http_contract_without_network(monkeypatch, kind):
    provider = LocalEmbeddings(timeout=3.0)

    def fake_open(req, timeout):
        assert req.full_url == ENDPOINT and req.get_method() == 'POST'
        assert req.get_header('Content-type') == 'application/json'
        assert json.loads(req.data) == {'texts': ['проверка', 'контракт'], 'kind': kind}
        assert timeout == 3.0
        blob = base64.b64encode(struct.pack('<4f', 0.0, 1.0, 1.0, 0.0)).decode()
        return io.BytesIO(json.dumps({'shape': [2, 2], 'f32': blob}).encode())

    monkeypatch.setattr(provider._opener, 'open', fake_open)
    assert provider.embed(['проверка', 'контракт'], kind) == [(0.0, 1.0), (1.0, 0.0)]


@pytest.mark.parametrize('shape,blob', [
    ([2, 2], b''), ([1, 2], b'low'), ([1, -2], b''), ([1, 1], struct.pack('<f', float('nan'))),
])
def test_http_bad_responses_fail_explicitly(monkeypatch, shape, blob):
    provider = LocalEmbeddings()
    reply = json.dumps({'shape': shape, 'f32': base64.b64encode(blob).decode()}).encode()
    monkeypatch.setattr(provider._opener, 'open', lambda *args, **kwargs: io.BytesIO(reply))
    with pytest.raises(EmbeddingError):
        provider.embed(['строка'], 'query')
