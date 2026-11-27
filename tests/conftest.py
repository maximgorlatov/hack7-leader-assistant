"""Общая изоляция проверок от живого стенда.

Модули демо хранят состояние в .runtime/ относительно текущей папки (план дня, засев почты,
календарь Google). Без изоляции проверки читали живой план дня и видели «Утверждено в 19:00».
Каждая проверка работает в своей папке: всё содержимое app видно по ссылкам, кроме .runtime.
"""
from __future__ import annotations

from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1]
SKIP = {'.runtime', '.env', '.git', '__pycache__', 'meeting-output'}


@pytest.fixture(autouse=True)
def _isolated_runtime(tmp_path_factory, monkeypatch):
    work = tmp_path_factory.mktemp('cwd')
    for item in APP.iterdir():
        if item.name not in SKIP:
            (work / item.name).symlink_to(item)
    monkeypatch.chdir(work)
    yield
