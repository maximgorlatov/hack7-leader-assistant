import pytest

from assistant.assignee_reply import ACCEPTED, BLOCKED, DONE, QUESTION, RESCHEDULE, understand


@pytest.mark.parametrize('text, status', [
    ('Ок', ACCEPTED),
    ('Принял, сделаю', ACCEPTED),
    ('Готово', DONE),
    ('Сравнение готово, отправил на почту', DONE),
    ('Нужен доступ к серверу от ИТ, без него не начну', BLOCKED),
    ('Не успеваю к понедельнику, можно перенести на среду?', RESCHEDULE),
    ('А какие модели сравнивать, только российские?', QUESTION),
    ('Партнёры ответили, собираю детали', ACCEPTED),
])
def test_reply_status_without_model(text, status):
    understood = understand(text, title='Сравнить модели', name='Дмитрий Козлов', settings={})
    assert understood.status == status
    assert f'«{text}»' in understood.for_leader()
    assert understood.next_step
