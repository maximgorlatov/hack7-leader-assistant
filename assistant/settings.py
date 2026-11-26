from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, replace
from pathlib import Path

from dotenv import dotenv_values

from .models import DATASET

PROFILE_ID = re.compile(r'[a-z][a-z0-9_-]{0,39}')
EXTERNAL_SETTINGS = (
    'ASSISTANT_PROFILES', 'ASSISTANT_STATE', 'ASSISTANT_DEMO_STATE', 'ASSISTANT_DATASET', 'ASSISTANT_DATASET_PROFILE',
    'WEB_TOKEN', 'WEB_COOKIE_SECURE', 'DEEPGRAM_API_KEY',
    'MODEL_PROVIDER', 'CODEX_LIB_PATH', 'MODEL_NAME', 'MODEL_BASE_URL', 'MODEL_API_KEY',
    'CHAT_PROVIDER', 'CLAUDE_BIN', 'CLAUDE_MODEL', 'ASSISTANT_PROTOCOLS',
)


def checked_id(value: str) -> str:
    if not PROFILE_ID.fullmatch(value):
        raise ValueError('ID профиля: 1–40 латинских букв, цифр, дефисов или подчёркиваний. Начните с буквы.')
    return value


@dataclass(frozen=True)
class Settings:
    env_file: Path = Path('.env')
    profiles: Path = Path('profiles')
    state: Path = Path('.runtime/live')
    dataset: Path = DATASET
    dataset_profile: str = 'p01'
    demo: bool = False

    @classmethod
    def load(cls, env_file: Path = Path('.env'), *, demo: bool = False) -> Settings:
        config = cls(env_file=env_file).env()
        return cls(
            env_file=env_file,
            profiles=Path(config.get('ASSISTANT_PROFILES') or 'profiles'),
            state=Path(config.get('ASSISTANT_DEMO_STATE' if demo else 'ASSISTANT_STATE')
                       or ('.runtime/demo' if demo else '.runtime/live')),
            dataset=Path(config.get('ASSISTANT_DATASET') or DATASET),
            dataset_profile=checked_id(config.get('ASSISTANT_DATASET_PROFILE') or 'p01'),
            demo=demo,
        )

    def dotenv(self) -> dict:
        return dotenv_values(self.env_file, interpolate=False)

    def env(self) -> dict:
        return {**self.dotenv(), **{key: os.environ[key] for key in EXTERNAL_SETTINGS if key in os.environ}}

    def chats(self) -> dict[int, str]:
        config = self.dotenv()
        try:
            pairs = json.loads(config.get('TELEGRAM_CHATS') or '{}')
            if not isinstance(pairs, dict):
                raise ValueError
            chats = {int(key): checked_id(value) for key, value in pairs.items()}
            if any(chat <= 0 for chat in chats) or len(chats) != len(pairs):
                raise ValueError
            if len(set(chats.values())) != len(chats):
                raise ValueError
        except (ValueError, TypeError) as exc:
            raise ValueError('TELEGRAM_CHATS должен сопоставлять личные chat_id и уникальные ID профилей') from exc
        return chats

    def data_for(self, profile_id: str) -> Path:
        if profile_id == self.dataset_profile:
            return self.dataset
        return self.state / 'data' / checked_id(profile_id)

    def active(self) -> Settings:
        pointer = self.state / 'active-run'
        if self.demo and pointer.is_file():
            run = pointer.read_text(encoding='ascii').strip()
            if re.fullmatch(r'run-[0-9a-f]{12}', run):
                return replace(self, state=self.state / run)
        return self
