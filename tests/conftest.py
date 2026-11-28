"""Общая изоляция проверок от живого стенда.

Модули демо хранят состояние в .runtime/ относительно текущей папки (план дня, засев почты,
календарь Google). Без изоляции проверки читали живой план дня и видели «Утверждено в 19:00».
Каждая проверка работает в своей папке: всё содержимое app видно по ссылкам, кроме .runtime.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from assistant.models import Organization

APP = Path(__file__).resolve().parents[1]
SKIP = {'.runtime', '.env', '.git', '__pycache__', 'meeting-output'}


@pytest.fixture(scope='session')
def customer_dataset():
    path = os.environ.get('ASSISTANT_DATASET')
    if not path:
        pytest.skip('Нужен набор задачи 7. Укажите ASSISTANT_DATASET перед запуском pytest.')
    return Path(path).resolve()


@pytest.fixture(scope='session')
def org_dataset():
    return APP / 'tests' / 'fixtures'


@pytest.fixture
def organization(org_dataset):
    return Organization.load(org_dataset / 'org_structure.csv')


@pytest.fixture(autouse=True)
def _isolated_runtime(tmp_path_factory, monkeypatch):
    work = tmp_path_factory.mktemp('cwd')
    for item in APP.iterdir():
        if item.name not in SKIP:
            (work / item.name).symlink_to(item)
    monkeypatch.chdir(work)
    yield
