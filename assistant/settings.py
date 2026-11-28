from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from dotenv import dotenv_values

from .models import DATASET

PROFILE_ID = re.compile(r'[a-z][a-z0-9_-]{0,39}')
DEMO_DATASET = Path('demo_dataset')
EXTERNAL_SETTINGS = (
    'ASSISTANT_PROFILES', 'ASSISTANT_STATE', 'ASSISTANT_DEMO_STATE', 'ASSISTANT_DATASET', 'ASSISTANT_DATASET_PROFILE',
    'WEB_TOKEN', 'WEB_COOKIE_SECURE', 'DEEPGRAM_API_KEY', 'DEEPGRAM_API_KEY_2', 'SPEECHKIT_API_KEY',
    'MODEL_PROVIDER', 'CODEX_LIB_PATH', 'MODEL_NAME', 'MODEL_BASE_URL', 'MODEL_API_KEY',
    'GIGACHAT_AUTH_KEY', 'GIGACHAT_SCOPE', 'GIGACHAT_MODEL', 'GIGACHAT_CA_FILE', 'MODEL_TARIFFS_RUB',
    'CHAT_PROVIDER', 'CLAUDE_BIN', 'CLAUDE_MODEL', 'MEETING_MODEL_PROVIDER',
    'GEMINI_PROTOCOL_MODEL', 'GEMINI_DIALOG_MODEL', 'ASSISTANT_PROTOCOLS',
    'ASSISTANT_TOPICS', 'ASSISTANT_TOPIC_OWNER', 'ASSISTANT_MEETING_OUTPUT',
    'ASSISTANT_SMTP_HOST', 'ASSISTANT_SMTP_PORT', 'ASSISTANT_SMTP_FROM', 'ASSISTANT_SMTP_USER',
    'ASSISTANT_SMTP_PASSWORD', 'ASSISTANT_SMTP_RECIPIENTS', 'ASSISTANT_MAIL_ALLOW_TO',
    'ASSISTANT_MAIL_SOURCE', 'ASSISTANT_IMAP_HOST', 'ASSISTANT_IMAP_PORT',
    'ASSISTANT_IMAP_USER', 'ASSISTANT_IMAP_PASSWORD', 'ASSISTANT_CALENDAR_SOURCE',
    'ASSISTANT_CALDAV_URL', 'ASSISTANT_CALDAV_USER', 'ASSISTANT_CALDAV_PASSWORD',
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
    topics: Path | None = None
    topic_owner: int = 100000001
    meeting_output: Path | None = None
    managed_mail: bool = False
    mail_source: str = 'csv'
    calendar_source: str = 'ics'
    confirm_expenses: bool = False
    mail_matrix: bool = False

    def __post_init__(self) -> None:
        if self.mail_source not in ('csv', 'imap'):
            raise ValueError('ASSISTANT_MAIL_SOURCE: csv или imap.')
        if self.calendar_source not in ('ics', 'caldav'):
            raise ValueError('ASSISTANT_CALENDAR_SOURCE: ics или caldav.')

    @classmethod
    def load(cls, env_file: Path = Path('.env'), *, demo: bool = False) -> Settings:
        config = cls(env_file=env_file).env()
        topics = Path('topics_group.json')
        if not topics.is_file():
            topics = Path('topics_group.example.json')
        return cls(
            env_file=env_file,
            profiles=Path(config.get('ASSISTANT_PROFILES') or 'profiles'),
            state=Path(config.get('ASSISTANT_DEMO_STATE' if demo else 'ASSISTANT_STATE')
                       or ('.runtime/demo' if demo else '.runtime/live')),
            dataset=Path(config.get('ASSISTANT_DATASET') or (DEMO_DATASET if demo else DATASET)),
            dataset_profile=checked_id(config.get('ASSISTANT_DATASET_PROFILE') or 'p01'),
            demo=demo,
            topics=Path(config.get('ASSISTANT_TOPICS') or topics),
            topic_owner=int(config.get('ASSISTANT_TOPIC_OWNER') or '100000001'),
            meeting_output=Path(config.get('ASSISTANT_MEETING_OUTPUT') or 'meeting-output'),
            managed_mail=True,
            confirm_expenses=True,
            mail_matrix=True,
            mail_source='csv' if demo else config.get('ASSISTANT_MAIL_SOURCE') or 'csv',
            calendar_source='ics' if demo else config.get('ASSISTANT_CALENDAR_SOURCE') or 'ics',
        )

    def dotenv(self) -> dict:
        return dotenv_values(self.env_file, interpolate=False)

    def env(self) -> dict:
        return {**self.dotenv(), **{key: os.environ[key] for key in EXTERNAL_SETTINGS if key in os.environ}}

    def static_chats(self) -> dict[int, str]:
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

    def chats(self) -> dict[int, str]:
        from .profile_store import Profiles

        chats = self.static_chats()

        profiles = Profiles(self.active())
        configured = chats.copy()
        for profile_id, path in profiles.paths().items():
            chat = profiles.private_chat(path)
            if chat is None:
                continue
            if ((chat in chats and chats[chat] != profile_id)
                    or (profile_id in configured.values() and configured.get(chat) != profile_id)):
                raise ValueError('ID личного чата уже привязан к другому профилю или указан в TELEGRAM_CHATS.')
            chats[chat] = profile_id
        return chats

    def data_for(self, profile_id: str) -> Path:
        if profile_id == self.dataset_profile:
            return self.dataset
        return self.state / 'data' / checked_id(profile_id)

    def replay_day(self) -> date | None:
        if self.demo:
            try:
                return date.fromisoformat((self.state / 'replay-day').read_text(encoding='ascii').strip())
            except FileNotFoundError:
                pass
        return None

    def active(self) -> Settings:
        pointer = self.state / 'active-run'
        if self.demo and pointer.is_file():
            run = pointer.read_text(encoding='ascii').strip()
            if re.fullmatch(r'run-[0-9a-f]{12}', run):
                return replace(self, state=self.state / run)
        return self
