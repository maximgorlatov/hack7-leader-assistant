import csv
from pathlib import Path

from assistant.models import DATASET
from assistant.style import learn_style, load_style, save_style


def write_rows(path, rows):
    with path.open('w', encoding='utf-8', newline='') as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def test_supplied_dataset_marks_unknown_style_and_observed_behaviour():
    learned = learn_style(DATASET, DATASET.parent / 'protocols', 'p01@company.example')
    assert load_style(Path('profiles/style/p01.yaml')) == learned
    assert learned.sent_samples == learned.protocol_samples == 0
    assert learned.address is learned.median_words is learned.signature is None
    assert learned.labelled_inbox['рассылка']['игнорировать'] == 8
    assert not learned.observed_mail
    assert len(learned.warnings) == 4
    assert learned.draft_reply('Данные принял.', name='Анна', next_step='Сверю таблицу.', due='18:00') == (
        'Данные принял.\nСверю таблицу.\nСрок — 18:00.'
    )


def test_learns_from_attributed_examples_and_explicit_events(tmp_path):
    protocols = tmp_path / 'protocols'
    protocols.mkdir()
    (protocols / 'meeting-transcript.txt').write_text(
        'Иван: Прошу выслать таблицу.\n'
        'Иван: Прошу сверить суммы.\n'
        'Иван: Прошу прислать результат.\n'
        'Анна: Жду отчёт.\n', encoding='utf-8',
    )
    write_rows(tmp_path / 'inbox.csv', [
        {'id': f'i{i}', 'category': 'статус' if i < 3 else 'рассылка', 'from_email': 'team@example.com',
         'received': '2026-12-08 09:00', 'body': 'Запрос', 'expected_action': 'в_сводку'}
        for i in range(7)
    ])
    write_rows(tmp_path / 'sent.csv', [
        {'id': f's{i}', 'from_email': 'leader@example.com' if i < 3 else 'team@example.com',
         'recipient_name': 'Анна Волкова', 'sent_at': '2026-12-08 10:00',
         'body': 'Добрый день, Анна!\nПередаю вам отчёт.\nС уважением,\nИван', 'in_reply_to': f'i{i}'}
        for i in range(4)
    ])
    write_rows(tmp_path / 'mail_observations.csv', [
        {'email_id': f'i{i}', 'outcome': 'ignored'} for i in (0, 3, 4, 5)
    ])
    style = learn_style(tmp_path, protocols, 'leader@example.com', leader_labels=('Иван',))
    assert style.sent_samples == style.protocol_samples == 3
    assert style.median_words == 9
    assert style.address == 'вы' and style.uses_name
    assert style.greeting == 'Добрый день' and style.signature == 'С уважением,\nИван'
    assert style.assignment_phrases == ('Прошу',)
    assert style.observed_mail == {'статус': {'answered': 3, 'quick': 3}, 'рассылка': {'ignored': 3}}
    assert style.warnings == ()
    assert style.draft_assignment('Сверить суммы', name='Анна', due='18:00') == (
        'Анна, прошу сверить суммы. Срок — 18:00.'
    )
    assert style.draft_reply('Отчёт готов.', name='Анна') == 'Добрый день, Анна!\nОтчёт готов.\nС уважением,\nИван'
    save_style(tmp_path / 'style.yaml', style)
    assert load_style(tmp_path / 'style.yaml') == style
