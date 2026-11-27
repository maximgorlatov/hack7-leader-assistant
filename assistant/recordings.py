from __future__ import annotations

import fcntl
import json
import logging
import os
import shutil
import subprocess
import time
import wave
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from .delivery import ADDRESS
from .meeting_protocol import Meeting, atomic_write, finalize, json_text
from .meeting_services import SAMPLE_RATE
from .profile_store import atomic_write as write_bytes
from .recording_stt import transcribe
from .service import RECORDING_SOURCE_PREFIX, Service

LOG = logging.getLogger(__name__)
PART_BYTES = 512 * 1024
MAX_BYTES = 512 * 1024 * 1024
MAX_PARTS = 10_000
MAX_SECONDS = 4 * 60 * 60
FORMATS = {'mp3': 'mp3', 'm4a': 'mov', 'mp4': 'mov', 'wav': 'wav', 'webm': 'matroska', 'ogg': 'ogg'}
KEYS = {'deepgram': 'DEEPGRAM_API_KEY', 'speechkit': 'SPEECHKIT_API_KEY'}


class RecordingError(ValueError):
    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


@contextmanager
def lock_folder(folder: Path):
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        raise RecordingError('Запись не найдена.', 404) from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


@contextmanager
def processing_lock(folder: Path):
    with lock_folder(folder):
        fd = os.open(folder / '.processing', os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise RecordingError('Запись обрабатывается.', 409) from None
    try:
        yield
    finally:
        os.close(fd)


def _join_audio(folder: Path, extension: str, count: int) -> Path:
    audio = folder / 'recording.wav'
    if audio.is_file():
        return audio
    joined = folder / f'.source.{extension}'
    temporary = folder / '.recording.wav'
    try:
        with joined.open('wb') as output:
            for index in range(count):
                with (folder / 'parts' / str(index)).open('rb') as part:
                    shutil.copyfileobj(part, output)
        try:
            subprocess.run(
                ['ffmpeg', '-nostdin', '-v', 'error', '-y', '-protocol_whitelist', 'file',
                 '-f', FORMATS[extension], '-i', str(joined), '-map', '0:a:0', '-vn', '-ac', '1',
                 '-ar', str(SAMPLE_RATE), '-c:a', 'pcm_s16le', '-t', str(MAX_SECONDS + 1), str(temporary)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=300,
            )
        except FileNotFoundError:
            raise RecordingError('На сервере требуется ffmpeg.') from None
        except subprocess.SubprocessError:
            raise RecordingError('Не удалось прочитать аудио. Проверьте формат записи.') from None
        with wave.open(str(temporary), 'rb') as source:
            if not source.getnframes():
                raise RecordingError('В файле нет звука.')
            if source.getnframes() > MAX_SECONDS * SAMPLE_RATE:
                raise RecordingError('Длительность записи превышает 4 часа.')
        temporary.replace(audio)
    finally:
        joined.unlink(missing_ok=True)
        temporary.unlink(missing_ok=True)
    return audio


class Recordings:
    def __init__(self, service: Service) -> None:
        self.service = service
        self.root = (service.directory / 'recordings').resolve()

    def folder(self, recording_id: UUID) -> Path:
        return self.root / recording_id.hex

    def read(self, folder: Path) -> dict:
        try:
            return json.loads((folder / 'recording.json').read_text(encoding='utf-8'))
        except FileNotFoundError:
            raise RecordingError('Запись не найдена.', 404) from None

    def _write(self, folder: Path, data: dict) -> None:
        atomic_write(folder / 'recording.json', json_text(data))

    def recent(self, limit: int = 20) -> list[dict]:
        items = []
        for path in self.root.glob('*/recording.json'):
            try:
                items.append(self.read(path.parent))
            except RecordingError:
                continue
        return sorted(items, key=lambda item: (item['created_at'], item['id']), reverse=True)[:limit]

    def start(self, recording_id: UUID, title: str, extension: str, provider: str,
              recipients: list[str]) -> dict:
        title = ' '.join(title.split())
        recipients = list(dict.fromkeys(address.strip() for address in recipients if address.strip()))
        if not title or len(title) > 160:
            raise RecordingError('Укажите название встречи длиной до 160 символов.')
        if extension not in FORMATS:
            raise RecordingError('Этот формат записи не поддерживается.')
        if any(not ADDRESS.fullmatch(address) for address in recipients):
            raise RecordingError('Проверьте адреса участников встречи.')
        if provider not in KEYS:
            raise RecordingError('Выберите сервис распознавания.')
        details = dict(id=str(recording_id), title=title, extension=extension, provider=provider, recipients=recipients)
        folder = self.folder(recording_id)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with lock_folder(folder):
            if (folder / 'recording.json').is_file():
                previous = self.read(folder)
                if any(previous[key] != value for key, value in details.items()):
                    raise RecordingError('Параметры этой записи уже заданы.', 409)
                return previous
            (folder / 'parts').mkdir(mode=0o700, exist_ok=True)
            state = dict(**details, created_at=self.service.clock().isoformat(), status='uploading', received=0, bytes=0)
            self._write(folder, state)
            return state

    def put(self, folder: Path, index: int, chunk: bytes) -> int:
        if not chunk or len(chunk) > PART_BYTES or not 0 <= index < MAX_PARTS:
            raise RecordingError('Недопустимый размер или номер части записи.')
        with lock_folder(folder):
            state = self.read(folder)
            path = folder / 'parts' / str(index)
            if path.is_file() and path.read_bytes() != chunk:
                raise RecordingError('Часть с этим номером уже принята и отличается.', 409)
            received = state['received']
            if index < received and path.is_file():
                return received
            if state['status'] != 'uploading' or index != received:
                raise RecordingError('Нужна следующая часть незавершённой записи.', 409)
            if state['bytes'] + len(chunk) > MAX_BYTES:
                raise RecordingError('Размер записи превышает 512 МБ.', 413)
            if not path.is_file():
                write_bytes(path, chunk)
            state.update(received=received + 1, bytes=state['bytes'] + len(chunk))
            self._write(folder, state)
            return state['received']

    def finish(self, folder: Path, count: int, ended_at: datetime) -> dict:
        with lock_folder(folder):
            state = self.read(folder)
            if not 1 <= count <= MAX_PARTS or count != state['received']:
                raise RecordingError('На сервер поступили ещё не все части записи.', 409)
            if state['status'] == 'uploading':
                if ended_at.tzinfo is None:
                    raise RecordingError('Укажите время завершения записи с часовым поясом.')
                ended_at = min(ended_at.astimezone(UTC), self.service.clock())
                state.update(status='queued', ended_at=ended_at.isoformat())
                self._write(folder, state)
            return state

    def process(self, folder: Path) -> None:
        try:
            with processing_lock(folder):
                state = self.read(folder)
                if state['status'] in ('ready', 'uploading'):
                    return
                state.update(status='processing', error=None)
                self._write(folder, state)
                try:
                    self._process(folder, state)
                except RecordingError as exc:
                    state.update(status='error', error=str(exc))
                except Exception as exc:
                    LOG.warning('Ошибка разбора записи %s (%s)', folder.name, type(exc).__name__)
                    state.update(status='error', error='Разбор встречи прерван. Повторите обработку.')
                self._write(folder, state)
        except RecordingError:
            # Another worker is active, or the user deleted the recording.
            return

    def _process(self, folder: Path, state: dict) -> None:
        ended_at = datetime.fromisoformat(state['ended_at'])
        day = ended_at.astimezone(self.service.profile.timezone).date().isoformat()
        meeting = Meeting(self.service.profile.id, state['title'], day, tuple(state['recipients']),
                          self.service.settings.demo)
        audio = _join_audio(folder, state['extension'], state['received'])
        transcript = folder / 'transcript.json'
        previous = json.loads(transcript.read_text(encoding='utf-8')) if transcript.is_file() else {}
        if not previous.get('segments'):
            provider = state['provider']
            key = self.service.settings.env().get(KEYS[provider])
            if not key:
                raise RecordingError(f'На сервере требуется {KEYS[provider]}.')
            organization = self.service.organization()
            people = {f'{person.id}@company.example': person.name for person in organization.people}
            names = [people.get(address.casefold()) for address in meeting.recipients]
            names = [name for name in names if name] or list(people.values())
            keyterms = list(dict.fromkeys([self.service.profile.name, *names]))[:40]
            segments = transcribe(audio, provider, key, keyterms)
            meeting.save_transcript(self.root, segments, error=None if segments else 'Речь не обнаружена.',
                                    folder=folder, ended_at=ended_at)
            if not segments:
                raise RecordingError('Речь не обнаружена. Прослушайте запись и проверьте микрофон.')
        data = json.loads(transcript.read_text(encoding='utf-8'))
        transcript_text = folder / 'meeting-transcript.txt'
        lines = []
        for segment in data['segments']:
            minutes, seconds = divmod(int(segment['start']), 60)
            speaker = segment['speaker']
            speaker = f'Спикер {speaker + 1}' if isinstance(speaker, int) else speaker or 'Спикер'
            lines.append(f"{minutes:02d}:{seconds:02d} · {speaker} · {segment['text']}")
        atomic_write(transcript_text, '\n'.join(lines) + '\n')
        with self.service.chat_memory() as memory:
            memory.index_recording(self.service.profile, transcript_text, meeting.title, day)
        elapsed = (self.service.clock() - ended_at).total_seconds()
        summary = finalize(folder, ended_at=time.monotonic() - elapsed, service=self.service)
        self.service.stage_protocol(f'{RECORDING_SOURCE_PREFIX}{folder.name}',
                                    summary.read_text(encoding='utf-8') + '\nВстреча записывалась.\n',
                                    ended_at, meeting.recipients)
        shutil.rmtree(folder / 'parts', ignore_errors=True)
        state['status'] = 'ready'

    def delete(self, folder: Path) -> None:
        with processing_lock(folder), lock_folder(folder):
            self.read(folder)
            with self.service.chat_memory() as memory:
                memory.remove_recording(self.service.profile, folder / 'meeting-transcript.txt')
            shutil.rmtree(folder)
