from __future__ import annotations

from pathlib import Path
import fcntl
from tempfile import NamedTemporaryFile

import yaml

from .profile import Profile, load_profile, profile_from_data
from .settings import Settings, checked_id

TEMPLATE = '_template.yaml'


def atomic_write(path: Path, data: bytes, *, create: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix='.tmp-', delete=False) as tmp:
        temporary = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.close()
            if create:
                path.hardlink_to(temporary)
            else:
                temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


class Profiles:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.source = settings.profiles
        self.edited = settings.state / 'profiles'

    def paths(self) -> dict[str, Path]:
        paths = {}
        for directory in (self.source, self.edited):
            for path in sorted(directory.glob('*.yaml')):
                if path.name == TEMPLATE:
                    continue
                profile = load_profile(path)
                paths[checked_id(profile.id)] = path
        return paths

    @staticmethod
    def private_chat(path: Path) -> int | None:
        return load_profile(path).telegram_chat

    def data(self, profile_id: str) -> dict:
        path = self.paths().get(checked_id(profile_id))
        if path is None:
            raise ValueError('Профиль не найден.')
        return yaml.safe_load(path.read_text(encoding='utf-8-sig'))

    def get(self, profile_id: str) -> Profile:
        return profile_from_data(self.data(profile_id))

    def template(self) -> dict:
        return yaml.safe_load((self.source / TEMPLATE).read_text(encoding='utf-8'))

    def save(self, data: dict, *, create: bool = False) -> Profile:
        profile = profile_from_data(data)
        checked_id(profile.id)
        self.edited.mkdir(parents=True, exist_ok=True)
        with (self.edited / '.profiles.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._save(profile, data, create=create)

    def _save(self, profile: Profile, data: dict, *, create: bool) -> Profile:
        profile_id = profile.id
        if profile.telegram_chat is not None:
            static = self.settings.static_chats()
            bound = self.settings.chats().get(profile.telegram_chat)
            if ((bound is not None and bound != profile_id)
                    or (profile_id in static.values() and static.get(profile.telegram_chat) != profile_id)):
                raise ValueError('Этот профиль или личный чат уже привязан в Telegram.')
        if create and profile_id in self.paths():
            raise ValueError('Профиль с таким ID уже есть.')
        if not create and profile_id not in self.paths():
            raise ValueError('Профиль не найден.')
        payload = yaml.safe_dump(data, allow_unicode=True, sort_keys=False).encode()
        try:
            atomic_write(self.edited / f'{profile_id}.yaml', payload, create=create)
        except FileExistsError as exc:
            raise ValueError('Профиль с таким ID уже есть.') from exc
        return profile
