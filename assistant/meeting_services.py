from __future__ import annotations

import asyncio
import base64
import binascii
import io
import json
import os
import time
import wave
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from dotenv import load_dotenv
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from .profile_store import atomic_write

SAMPLE_RATE = 16_000
WAV_CHECKPOINT = 10
GEMINI = 'https://generativelanguage.googleapis.com/v1beta'


@dataclass(frozen=True)
class Segment:
    speaker: int | str | None
    start: float
    end: float
    text: str


def wav_sink(wav: wave.Wave_write, audio: BinaryIO) -> Callable[[bytes], None]:
    checkpoint = time.monotonic()

    def write(packet: bytes) -> None:
        nonlocal checkpoint
        now = time.monotonic()
        if now >= checkpoint:
            wav.writeframes(packet)
            audio.flush()
            checkpoint = now + WAV_CHECKPOINT
        else:
            wav.writeframesraw(packet)

    return write


def deepgram_segments(event: dict) -> list[Segment]:
    alternative, *_ = event.get('channel', {}).get('alternatives') or [{}]
    words = alternative.get('words', [])
    result = []
    for word in words:
        speaker = word.get('speaker')
        text = word.get('punctuated_word') or word['word']
        if result and result[-1].speaker == speaker:
            prev = result.pop()
            result.append(Segment(speaker, prev.start, word['end'], f'{prev.text} {text}'))
        else:
            result.append(Segment(speaker, word['start'], word['end'], text))
    if not result and (text := alternative.get('transcript', '').strip()):
        start = event.get('start', 0)
        result.append(Segment(None, start, start + event.get('duration', 0), text))
    return result


class Deepgram:
    def __init__(self, *, keyterms: list[str], on_speech: Callable[[str], None] | None = None,
                 on_final: Callable[[Segment], None] | None = None, api_key: str | None = None) -> None:
        api_key = api_key or os.environ.get('DEEPGRAM_API_KEY')
        options = {
            'model': 'nova-3', 'language': 'ru', 'diarize_model': 'v1',
            'encoding': 'linear16', 'sample_rate': SAMPLE_RATE, 'channels': 1,
            'interim_results': 'true', 'smart_format': 'true', 'endpointing': 350,
            'keyterm': keyterms,
        }
        self.connection = connect(
            f'wss://api.deepgram.com/v1/listen?{urlencode(options, doseq=True)}',
            additional_headers={'Authorization': f'Token {api_key}'},
            open_timeout=10, close_timeout=2,
        ) if api_key else None
        self.on_speech = on_speech
        self.on_final = on_final
        self.segments: list[Segment] = []
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=80)
        self.error: str | None = None if api_key else 'Не указан ключ Deepgram'
        self.closing = False
        self.finished = False
        self.audio_bytes = 0
        self.recorded_bytes = 0
        self.record: Callable[[bytes], None] | None = None

    def feed(self, data: str) -> None:
        if self.closing:
            return
        try:
            packet = base64.b64decode(data, validate=True)
            if len(packet) != 4096:
                raise ValueError('Неверный размер PCM-пакета')
            if self.record is not None:
                self.record(packet)
                self.recorded_bytes += len(packet)
            if not self.error:
                self.queue.put_nowait(packet)
        except (ValueError, binascii.Error, asyncio.QueueFull):
            self.error = 'Поток PCM из Chromium повреждён или переполнен'

    async def __aenter__(self) -> Deepgram:
        if self.connection is None:
            raise RuntimeError(self.error)
        self.socket = await self.connection.__aenter__()
        self.sender = asyncio.create_task(self._send())
        self.receiver = asyncio.create_task(self._receive())
        return self

    async def __aexit__(self, *exc) -> None:
        for task in (self.sender, self.receiver):
            task.cancel()
        await asyncio.gather(self.sender, self.receiver, return_exceptions=True)
        await self.connection.__aexit__(*exc)

    async def _send(self) -> None:
        try:
            while True:
                try:
                    packet = await asyncio.wait_for(self.queue.get(), timeout=3)
                except TimeoutError:
                    await self.socket.send('{"type":"KeepAlive"}')
                    continue
                if packet is None:
                    await self.socket.send('{"type":"CloseStream"}')
                    return
                await self.socket.send(packet)
                self.audio_bytes += len(packet)
        except ConnectionClosed as exc:
            self.error = f'Deepgram прервал отправку, код {exc.code}'

    async def _receive(self) -> None:
        try:
            async for message in self.socket:
                event = json.loads(message)
                if event.get('type') == 'Error':
                    self.error = 'Deepgram вернул ошибку распознавания'
                    return
                if event.get('type') == 'Metadata' and self.closing:
                    self.finished = True
                if event.get('type') != 'Results':
                    continue
                segments = deepgram_segments(event)
                if segments and self.on_speech is not None and not self.closing:
                    self.on_speech(' '.join(segment.text for segment in segments))
                if event.get('is_final'):
                    self.segments.extend(segments)
                    if self.on_final is not None and not self.closing:
                        for segment in segments:
                            self.on_final(segment)
            if not self.closing:
                self.error = 'Deepgram закрыл поток во время встречи'
        except ConnectionClosed as exc:
            self.error = f'Deepgram закрыл поток, код {exc.code}'
        except (ValueError, TypeError, KeyError):
            self.error = 'Deepgram вернул результат неожиданного формата'

    async def finish(self) -> None:
        self.closing = True
        if self.error:
            return
        try:
            await asyncio.wait_for(self.queue.put(None), timeout=1)
            await asyncio.wait_for(asyncio.gather(self.sender, self.receiver), timeout=8)
        except TimeoutError:
            self.error = 'Deepgram не подтвердил завершение потока за отведённое время'
        if not self.error and not self.finished:
            self.error = 'Deepgram закрыл поток без итоговых метаданных'


def gemini_key() -> str:
    load_dotenv(Path.home() / '.config/gemini.env')
    key = os.environ.get('GEMINI_API_KEY') or os.environ.get('GOOGLE_API_KEY')
    if not key:
        raise ValueError('Задайте GEMINI_API_KEY в окружении или ~/.config/gemini.env')
    return key


def gemini_json(method: str, payload: dict, *, timeout: int) -> dict:
    request = Request(
        f'{GEMINI}/{method}',
        data=json.dumps(payload, ensure_ascii=False).encode(),
        headers={'Content-Type': 'application/json', 'x-goog-api-key': gemini_key()},
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except HTTPError as exc:
        raise RuntimeError(f'Gemini вернул HTTP {exc.code}') from None


def model_method(model: str) -> str:
    return f'models/{quote(model, safe="")}:generateContent'


class Voice:
    def __init__(self, piper_model: Path | None, *, voice: str | None = None,
                 speechkit_key: str = '', cache_dir: Path | None = None) -> None:
        self.piper_model = piper_model
        self.piper = None
        self.speechkit_key = speechkit_key or os.environ.get('MEETING_TTS_API_KEY', '')
        self.voice = voice or ('anton' if self.speechkit_key else None)
        self.cache_dir = cache_dir or Path('meeting-output/tts_cache_yandex135')

    def say(self, text: str) -> bytes:
        start = time.monotonic()
        if self.piper_model is not None:
            audio = self._piper(text)
        else:
            import hashlib
            # Яндекс SpeechKit используется как постоянный голос аватара.
            cache_key = f'{self.voice}\0{text}' if self.voice else text
            cache = self.cache_dir / (hashlib.sha256(cache_key.encode()).hexdigest()[:24] + '.wav')
            if cache.is_file():
                audio = cache.read_bytes()
            else:
                last = None
                for attempt in range(3):
                    try:
                        audio = self._speechkit(text)
                        break
                    except Exception as exc:  # noqa: BLE001 — повтор того же голоса
                        last = exc
                        print(f'TTS SpeechKit: повтор {attempt + 1} ({type(exc).__name__})', flush=True)
                        time.sleep(2 * (attempt + 1))
                else:
                    raise RuntimeError(f'SpeechKit недоступен: {last}')
                atomic_write(cache, audio)
        with wave.open(io.BytesIO(audio), 'rb') as wav:
            duration = wav.getnframes() / wav.getframerate()
        elapsed = time.monotonic() - start
        print(f'TTS {self.name}: синтез {elapsed:.3f} с, аудио {duration:.2f} с', flush=True)
        return audio

    def _speechkit(self, text: str) -> bytes:
        import subprocess
        helper = os.environ.get('MEETING_TTS_HELPER') or '/usr/local/lib/jarvis_call/tts.py'
        if self.voice:
            mp3 = self._speechkit_variant(text, helper)
        else:
            mp3 = subprocess.run(['sudo', '-n', '-u', 'dev', 'python3', helper], input=text.encode(),
                                 capture_output=True, timeout=30, check=True).stdout
        if not mp3:
            raise RuntimeError('SpeechKit не вернул аудио')
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'voice.wav'
            subprocess.run(['ffmpeg', '-v', 'error', '-i', 'pipe:0', '-filter:a', 'atempo=0.9', '-ac', '1', '-ar', str(SAMPLE_RATE),
                            '-c:a', 'pcm_s16le', str(out)], input=mp3, capture_output=True, timeout=30, check=True)
            return out.read_bytes()

    def _speechkit_variant(self, text: str, helper: str) -> bytes:
        import subprocess

        if self.speechkit_key:
            body = json.dumps({'text': text, 'hints': [{'voice': self.voice}, {'speed': float(os.environ.get('MEETING_TTS_SPEED') or 1.15)}],
                               'outputAudioSpec': {'containerAudio': {'containerAudioType': 'MP3'}}}).encode()
            request = Request('https://tts.api.cloud.yandex.net/tts/v3/utteranceSynthesis', data=body,
                              headers={'Authorization': f'Api-Key {self.speechkit_key}',
                                       'Content-Type': 'application/json'})
            try:
                with urlopen(request, timeout=10) as response:
                    pieces = [json.loads(line).get('result', {}).get('audioChunk', {}).get('data')
                              for line in response if line.strip()]
                audio = b''.join(base64.b64decode(piece, validate=True) for piece in pieces if piece)
                if audio:
                    return audio
            except (OSError, ValueError):
                pass  # The project's SpeechKit key may be scoped to STT.

        # Keep the host's SpeechKit credentials in the same helper used by the avatar.
        script = '''
import runpy
import sys

tts = runpy.run_path(sys.argv[1])
env = tts['load_env']()
audio = tts['v3'](sys.stdin.read(), env['YANDEX_SPEECHKIT_API_KEY'], env['YANDEX_FOLDER_ID'], sys.argv[2], '')
if audio:
    sys.stdout.buffer.write(audio)
else:
    sys.exit(4)
'''
        argv = ['python3', '-c', script, helper, self.voice]
        result = subprocess.run(argv, input=text.encode(), capture_output=True, timeout=30)
        if result.returncode == 0:
            return result.stdout
        return subprocess.run(['sudo', '-n', '-u', 'dev', *argv], input=text.encode(),
                              capture_output=True, timeout=30, check=True).stdout

    @property
    def name(self) -> str:
        return 'Piper' if self.piper_model is not None else 'Yandex SpeechKit'

    def _piper(self, text: str) -> bytes:
        if self.piper is None:
            try:
                import onnxruntime
                from piper import PiperVoice
                from piper.config import PiperConfig
            except ImportError:
                raise ValueError('Для --piper-model установите piper-tts') from None
            model = self.piper_model
            config = PiperConfig.from_dict(json.loads(Path(f'{model}.json').read_text(encoding='utf-8')))
            options = onnxruntime.SessionOptions()
            options.intra_op_num_threads = 2
            options.inter_op_num_threads = 1
            session = onnxruntime.InferenceSession(str(model), sess_options=options,
                                                   providers=['CPUExecutionProvider'])
            self.piper = PiperVoice(session, config)
        output = io.BytesIO()
        with wave.open(output, 'wb') as wav:
            self.piper.synthesize_wav(text, wav)
        return output.getvalue()

    @staticmethod
    def _gemini(text: str) -> bytes:
        model = os.environ.get('GEMINI_TTS_MODEL', 'gemini-3.8-flash-lite-tts')
        response = gemini_json('interactions', {
            'model': model,
            'input': text,
            'store': False,
            'response_format': {'type': 'audio'},
            'generation_config': {'speech_config': [{'voice': 'Iapetus'}]},
        }, timeout=20)
        try:
            audio = next(part for step in reversed(response['steps']) if step['type'] == 'model_output'
                         for part in step['content'] if part['type'] == 'audio')
            wav = base64.b64decode(audio['data'], validate=True)
        except (KeyError, IndexError, StopIteration, ValueError):
            raise RuntimeError('Gemini не вернул аудио TTS') from None
        if not wav.startswith(b'RIFF'):
            raise RuntimeError('Gemini TTS вернул аудио без WAV-заголовка')
        return wav
