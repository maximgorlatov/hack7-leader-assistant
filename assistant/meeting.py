from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import re
import signal
import subprocess
import sys
import tempfile
import time
import wave
from collections import deque
from contextlib import AsyncExitStack
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image, ImageDraw, ImageFont, ImageOps
from playwright.async_api import Error as BrowserError
from playwright.async_api import Page, async_playwright
from websockets.exceptions import WebSocketException

from .embeddings import HashEmbeddings
from .delivery import ADDRESS
from .memory import Memory
from .meeting_promises import (ADDRESSED, CLOSING_REPLY, DISTRIBUTE_REPLY, WRAPUP, answer_meeting_request,
                               asks_to_distribute, confirms_meeting_close)
from .meeting_dialog import Dialog
from .meeting_protocol import AGENT, Meeting, finalize
from .meeting_services import SAMPLE_RATE, Deepgram, Segment, Voice, wav_sink
from .meeting_wrapup import compose_wrapup
from .model_usage import track
from .profile import load_profile
from .profile_store import atomic_write
from .protocols import parse_protocol
from .service import Service
from .settings import Settings

ORIGIN = 'https://telemost.yandex.ru'
FRAMES = ('mouth_closed', 'mouth_open_small', 'mouth_round', 'mouth_open_wide', 'eyes_closed')
CONTINUE = re.compile(r'^(?:Продолжить|Открыть|Подключиться|Войти) в браузере$', re.I)
JOIN = re.compile(r'^(?:Подключиться(?: к (?:видеовстрече|встрече|видеозвонку|звонку))?|'
                  r'Войти (?:как гость|во встречу|в звонок|без аккаунта)|'
                  r'Присоединиться(?: к (?:видеовстрече|встрече|звонку))?|Продолжить без входа)$', re.I)
LEAVE = re.compile(r'^(?:(?:Покинуть|Завершить) (?:видеовстречу|встречу|звонок)(?: для всех)?|'
                   r'Выйти из (?:видеовстречи|встречи|звонка)|Положить трубку)$', re.I)
ROOM_ERROR = re.compile(r'^(?:Такого звонка нет|Такой встречи нет|Звонок заверш[её]н|Встреча завершена|'
                        r'Видеовстреча завершена|Не удалось подключиться|Вам отказано в доступе)$', re.I)
WAKE_WORD = re.compile(r'\bагент\b', re.I)
AVATAR_NAME = 'ИИ-агент Ивана Петрова'
LEADER_NAME = 'Ивана Петрова'
THINKING = 'Секунду.'
REFERENCES = re.compile(r'\s+⟨s\d+(?:, s\d+)*⟩')
ENABLE_MICROPHONE = re.compile(r'^Включить микрофон$', re.I)
ENABLE_CAMERA = re.compile(r'^Включить камеру$', re.I)


def portrait(directory: Path, name: str) -> Image.Image:
    with Image.open(directory / f'{name}.png') as image:
        return ImageOps.fit(image.convert("RGB"), (720, 720), Image.Resampling.LANCZOS)


def portrait_script(directory: Path, static: bool, *, file_microphone: bool = False) -> str:
    portraits = []
    for name in () if static else FRAMES:
        compressed = io.BytesIO()
        portrait(directory, name).save(compressed, 'JPEG', quality=90)
        portraits.append(base64.b64encode(compressed.getvalue()).decode('ascii'))
    options = json.dumps({'origin': ORIGIN, 'frames': portraits, 'static': static,
                          'fileMicrophone': file_microphone})
    js = Path(__file__).with_name('meeting_media.js').read_text(encoding='utf-8')
    return f'({js})({options})'


def still_camera(directory: Path, output: Path) -> None:
    frame = Image.new('RGB', (640, 360), '#202936')
    frame.paste(portrait(directory, FRAMES[0]), (140, 0))
    draw = ImageDraw.Draw(frame)
    draw.rectangle((18, 310, 188, 344), fill='#132033')
    font = ImageFont.truetype('DejaVuSans-Bold.ttf', 16)
    draw.text((30, 315), 'ИИ-агент', font=font, fill='white')
    try:
        subprocess.run(
            ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-f', 'rawvideo',
             '-pixel_format', 'rgb24', '-video_size', '640x360', '-framerate', '5',
             '-i', 'pipe:0', '-frames:v', '1', '-pix_fmt', 'yuv420p', str(output)],
            input=frame.tobytes(), capture_output=True, timeout=15, check=True,
        )
    except subprocess.CalledProcessError:
        raise RuntimeError('FFmpeg не подготовил статичную камеру Y4M') from None


def room_url(value: str) -> str:
    url = urlsplit(value)
    if (url.scheme, url.netloc) != ('https', 'telemost.yandex.ru') or not re.fullmatch(r'/j/[\w-]+/?', url.path):
        raise argparse.ArgumentTypeError('Ожидается ссылка вида https://telemost.yandex.ru/j/НОМЕР')
    return value


async def visible(locators):
    for locator in locators:
        for item in await locator.all():
            if await item.is_visible():
                return item
    return None


def buttons(page: Page, pattern: re.Pattern):
    return (
        page.get_by_role('button', name=pattern),
        page.get_by_role('link', name=pattern),
        page.get_by_title(pattern),
    )


CLOSE_QUIET_MS = 8000
# Отпустить агента: «можешь отключаться», «агент, отключайся», «всем спасибо, до свидания», «можешь идти».
DISMISS = re.compile(r'(можешь|можете|можно)\s+(отключ|выход|идти|уходить|быть свобод|покинуть)|'
                     r'\bотключайся|\bотключайтесь|\bвыходи\b|до свидания|всем пока|\bвсе свободны', re.I)


async def leave_control(page: Page):
    return await visible(buttons(page, LEAVE))


async def join_room(page: Page, args, name: str, stopped: asyncio.Event) -> None:
    response = await page.goto(args.url, wait_until='domcontentloaded', timeout=30_000)
    if response is not None and response.status >= 400:
        raise RuntimeError(f'Телемост вернул HTTP {response.status}')
    deadline = time.monotonic() + args.join_timeout
    click_after = 0.0
    while not stopped.is_set() and time.monotonic() < deadline:
        prejoin = None
        for frame in page.frames:
            if 'private-join' in frame.url:
                candidate = frame.get_by_text('Подключиться', exact=True)
                if await candidate.count() and await candidate.first.is_visible():
                    prejoin = candidate.first
                    break
        if prejoin is None and await leave_control(page):
            try:
                status = await media_frame(page).evaluate('() => window.meetingMedia && window.meetingMedia.status()')
            except BrowserError:
                status = None
            if status and status.get('connected'):
                await media_frame(page).evaluate('() => window.meetingMedia.ready()')
                return
        if error := await visible((page.get_by_text(ROOM_ERROR),)):
            raise RuntimeError(f'Телемост: {await error.inner_text()}')
        if args.manual_join or time.monotonic() < click_after:
            await asyncio.sleep(0.25)
            continue
        try:
            scopes = (frame, page) if prejoin is not None else (page,)
            name_field = await visible(locator for scope in scopes for locator in (
                scope.get_by_role('textbox', name=re.compile(r'имя|как вас зовут', re.I)),
                scope.get_by_placeholder(re.compile(r'имя|гость', re.I)),
                scope.locator('input[autocomplete="name"], input[name="name"], input[value="Гость"]'),
            ))
            if name_field and await name_field.is_editable() and await name_field.input_value() != name:
                await name_field.fill(name, timeout=2000)
            control = prejoin or await visible((*buttons(page, CONTINUE), *buttons(page, JOIN)))
            if control and await control.is_enabled():
                await control.click(timeout=2000)
                click_after = time.monotonic() + 2.5
        except BrowserError:
            # Telemost can replace the pre-join controls during device setup.
            if page.is_closed():
                raise
        await asyncio.sleep(0.25)
    raise RuntimeError('Вход остановлен или истёк таймаут. Для ручного входа используйте --headed --manual-join.')


def media_frame(page: Page):
    """Telemost runs the call inside the private-join iframe; meetingMedia lives there."""
    for frame in page.frames:
        if 'private-join' in frame.url:
            return frame
    return page


async def speak(page: Page, wav: bytes) -> None:
    await media_frame(page).evaluate('wav => window.meetingMedia.speak(wav)', base64.b64encode(wav).decode('ascii'))


async def enable_devices(page: Page, *, camera: bool) -> None:
    desired = (ENABLE_MICROPHONE, ENABLE_CAMERA) if camera else (ENABLE_MICROPHONE,)
    for pattern in desired:
        if control := await visible(buttons(page, pattern)):
            if await control.is_enabled():
                await control.click(timeout=1300)


class Stop:
    def __init__(self) -> None:
        self.event = asyncio.Event()
        self.at: float | None = None

    def set(self, at: float | None = None) -> None:
        if not self.event.is_set():
            self.at = time.monotonic() if at is None else at
            self.event.set()


class Turn:
    def __init__(self) -> None:
        self.ignore_until = 0.0
        self.requests: deque[str] = deque(maxlen=8)
        self.pending: list[Segment] = []

    def start_speaking(self) -> None:
        self.ignore_until = float('inf')

    def end_speaking(self) -> None:
        self.ignore_until = time.monotonic() + 0.8

    def final(self, segment: Segment) -> None:
        text = segment.text.strip()
        # Deepgram иногда присылает ту же фразу дважды — второй раз не отвечаем.
        previous = getattr(self, 'last_segment', None)
        if not text or (previous and previous.text.strip() == text
                        and (segment.start == previous.start or segment.start < previous.end)):
            return
        self.last_segment = segment
        self.pending.append(segment)
        if time.monotonic() >= self.ignore_until and (match := ADDRESSED.search(segment.text)):
            self.requests.append(match[1])


def prepare(args, meeting: Meeting, leader: str) -> list[tuple[str, bytes]]:
    with Memory(args.memory_db, HashEmbeddings()) as memory:
        questions = memory.for_profile(meeting.profile_id).prep_questions(
            meeting.title, before=date.fromisoformat(meeting.day),
        )[:args.questions]
    print(f'Вопросов из предыдущего протокола: {len(questions)}', flush=True)
    if not questions:
        print('Подходящий прошлый протокол не найден. Проверьте заголовок встречи и индекс памяти.', flush=True)
    voice = Voice(args.piper_model)
    greeting = f'Всем привет, это ИИ-агент {leader}.'
    texts = [REFERENCES.sub('', q.question) for q in questions]
    # Живой диалог: сразу задаём только первый вопрос, остальные помощник задаёт по ходу разговора.
    args.dialog_agenda = texts[1:]
    args.opening_question = next(iter(texts), None)
    args.filler_clip = voice.say(THINKING)
    return [(text, voice.say(text)) for text in [greeting, *texts[:1]]]


async def watch_meeting(page: Page, args, stop: Stop, stt: Deepgram,
                        turn: Turn, clips: list[tuple[str, bytes]], service: Service,
                        meeting: Meeting, folder: Path, agent_segments: list[Segment]) -> str | None:
    started = time.monotonic()
    deadline = started + args.seconds if args.seconds else float('inf')
    absent_at = None
    closing = {'at': 0.0}
    speech = None
    question_at = started
    audio_announced = False
    video_announced = False
    spoken = 0
    wrapped = False
    recorded_lines = 0

    config = service.settings.env()
    dialog = Dialog(meeting.title, args.leader, date.fromisoformat(meeting.day),
                    list(getattr(args, 'dialog_agenda', [])), settings=config)
    filler = getattr(args, 'filler_clip', None)

    def log_speech(speaker: str, text: str) -> None:
        with (folder / 'dialog.txt').open('a', encoding='utf-8') as log:
            log.write(f'{speaker}: {" ".join(text.split())}\n')

    def log_event(**event) -> None:
        with (folder / 'turns.jsonl').open('a', encoding='utf-8') as log:
            log.write(json.dumps(event, ensure_ascii=False) + '\n')

    async def play(text: str, clip: bytes, *, filler: bool = False) -> Segment:
        nonlocal recorded_lines
        recorded_lines += 1
        atomic_write(folder / f'avatar-{recorded_lines:04d}.wav', clip)
        start = stt.recorded_bytes / (2 * SAMPLE_RATE)
        await speak(page, clip)
        end = stt.recorded_bytes / (2 * SAMPLE_RATE)
        log_speech(AGENT, text)
        segment = Segment(AGENT, start, end, ' '.join(text.split()))
        agent_segments.append(segment)
        if not filler:
            dialog.said(text)
        return segment

    def log_answer(kind: str, utterance: str, bounds: tuple[float, float], result: Segment) -> None:
        question_start, question_end = bounds
        log_event(kind=kind, question=utterance, answer=result.text, question_start=question_start,
                  question_end=question_end,
                  audio_start=result.start, audio_end=result.end,
                  latency_seconds=round(max(0, result.start - question_end), 3))

    async def answer(utterance: str, bounds: tuple[float, float], phrase: str, *, kind: str) -> None:
        result = await play(phrase, await asyncio.to_thread(Voice(args.piper_model).say, phrase))
        log_answer(kind, utterance, bounds, result)

    async def converse(utterance: str, bounds: tuple[float, float]) -> None:
        started_at = time.monotonic()
        dialog.today = service.today()
        with track(service, 'meeting', folder.name):
            thinking = asyncio.create_task(asyncio.to_thread(dialog.reply, utterance))
        try:
            done, _ = await asyncio.wait({thinking}, timeout=2.5)
            if not done and filler:
                segment = await play(THINKING, filler, filler=True)
                log_answer('filler', utterance, bounds, segment)
            try:
                phrase = await thinking
            except Exception as exc:  # noqa: BLE001 — встреча не должна падать из-за модели
                print(f'Диалог: ответ недоступен ({type(exc).__name__})', flush=True)
                phrase = 'Простите, не расслышал. Повторите, пожалуйста.'
        finally:
            if not thinking.done():
                thinking.cancel()
                await asyncio.gather(thinking, return_exceptions=True)
        print(f'Ответ за {time.monotonic() - started_at:.1f} с: {phrase or "(молчу)"}', flush=True)
        if phrase:
            await answer(utterance, bounds, phrase, kind='dialog')
        else:
            log_event(kind='silent', question=utterance, answer='', question_start=bounds[0], question_end=bounds[1])

    async def respond(request: str, utterance: str, bounds: tuple[float, float]) -> None:
        if WRAPUP.fullmatch(request):
            try:
                day = date.fromisoformat(meeting.day)
                with track(service, 'meeting', folder.name):
                    summary = await asyncio.to_thread(compose_wrapup, meeting.title, day, tuple(stt.segments),
                                                      settings=config)
                tasks = parse_protocol(summary.protocol, folder.name, meeting_day=day).mentions
                lines = [f'Подвожу итог встречи. Поручений в черновике — {len(tasks)}.']
                for task in tasks[:3]:
                    if len(task.title) <= 140:
                        lines.append(f'В черновике записано «{task.title}».')
                lines.append('Исполнители и сроки указаны для утверждения в протоколе.')
                phrase = ' '.join(lines)
            except (ValueError, OSError, KeyError, TypeError, RuntimeError):
                phrase = 'Устный итог недоступен. Запись встречи продолжается.'
        else:
            phrase = await asyncio.to_thread(answer_meeting_request, service, folder.name, request)
        await answer(utterance, bounds, phrase, kind='request')

    async def confirm_close(utterance: str, bounds: tuple[float, float], reply: str = CLOSING_REPLY) -> None:
        await answer(utterance, bounds, reply, kind='close')
        # Не выходим: руководитель может обсудить ещё вопрос. Уходим только когда отпустят («можешь отключаться»).
        closing['confirmed'] = time.monotonic()

    async def dismiss(utterance: str, bounds: tuple[float, float]) -> None:
        await answer(utterance, bounds, 'Хорошо, до связи.', kind='close')
        closing['at'] = time.monotonic()

    async def intro(text: str, clip: bytes, last: bool) -> None:
        started_at = datetime.now(UTC).isoformat()
        segment = await play(text, clip)
        log_event(kind='intro', answer=segment.text, started_at=started_at,
                  audio_start=segment.start, audio_end=segment.end)
        if last:
            log_event(kind='intro_done')

    if not clips:
        log_event(kind='intro_unavailable')

    try:
        while not stop.event.is_set():
            now = time.monotonic()
            if now >= deadline:
                stop.set(deadline)
                break
            if await visible((page.get_by_text(ROOM_ERROR),)):
                stop.set()
                break
            if await leave_control(page):
                absent_at = None
            else:
                if absent_at is None:
                    try:
                        await page.screenshot(path=str(folder / f'absent-{int(now)}.png'))
                    except BrowserError:
                        pass
                    print('Кнопка выхода не видна — закрываю всплывающие окна', flush=True)
                try:
                    await page.keyboard.press('Escape')
                    popup = await visible((page.get_by_role('button', name=re.compile(
                        r'^(?:Понятно|Хорошо|ОК|OK|Закрыть|Продолжить|Остаться|Я здесь)$', re.I)),))
                    if popup:
                        await popup.click(timeout=1000)
                except BrowserError:
                    pass
                absent_at = absent_at or now
                if now - absent_at >= 90:
                    stop.set(absent_at)
                    break
            status = await media_frame(page).evaluate('() => window.meetingMedia.status()')
            if status['error']:
                return status['error']
            if closing['at'] and not speech:
                print('Отпустили со встречи — выхожу', flush=True)
                stop.set()
                break
            if status['sendingAudio'] and not audio_announced:
                print('Виртуальный микрофон подключён к WebRTC', flush=True)
                audio_announced = True
            if status['sendingVideo'] and not video_announced:
                print('Камера аватара подключена к WebRTC', flush=True)
                video_announced = True
            if speech and speech.done():
                try:
                    await speech
                except (ValueError, OSError, RuntimeError, BrowserError) as exc:
                    print(f'Реплика аватара недоступна ({type(exc).__name__})', flush=True)
                speech = None
                turn.end_speaking()
                question_at = time.monotonic() + 0.3
            first = spoken == 0
            tail_text = turn.pending[-1].text.rstrip() if turn.pending else ''
            # Дослушиваем: законченная фраза — 1,8 с тишины, оборванная — 3,5 с.
            pending_quiet = status['quietMs'] >= (1800 if tail_text.endswith(('.', '?', '!')) else 3500)
            if not speech and status['sendingAudio'] and turn.pending and now >= question_at and pending_quiet:
                segments, turn.pending = turn.pending, []
                for seg in segments:
                    dialog.heard(f'Участник {seg.speaker}' if seg.speaker is not None else 'Участник', seg.text)
                utterance = ' '.join(seg.text for seg in segments)
                bounds = min(seg.start for seg in segments), max(seg.end for seg in segments)
                last_said = dialog.history_said[-1] if dialog.history_said else ''
                # Отвечает, если обратились по имени, или это первый ответ на его вопрос повестки.
                to_me = bool(WAKE_WORD.search(utterance)) or last_said == getattr(args, 'opening_question', None)
                print(f'Слышу{" (мне)" if to_me else ""}: {utterance}', flush=True)
                if DISMISS.search(utterance):
                    log_speech('Участник', utterance)
                    turn.requests.clear()
                    turn.start_speaking()
                    clips.clear()
                    speech = asyncio.create_task(dismiss(utterance, bounds))
                    continue
                if asks_to_distribute(utterance):
                    log_speech('Участник', utterance)
                    turn.requests.clear()
                    turn.start_speaking()
                    clips.clear()
                    speech = asyncio.create_task(confirm_close(utterance, bounds, DISTRIBUTE_REPLY))
                    continue
                if not to_me:
                    dialog.history_said.append('')
                    continue
                log_speech('Участник', utterance)
                request = next((r for r in reversed(turn.requests)), None)
                turn.requests.clear()
                command = request and (WRAPUP.fullmatch(request) or re.match(r'(напомни|какой срок|когда срок)', request, re.I))
                turn.start_speaking()
                if confirms_meeting_close(utterance):
                    clips.clear()
                    speech = asyncio.create_task(confirm_close(utterance, bounds))
                elif command and (not WRAPUP.fullmatch(request) or not wrapped):
                    if WRAPUP.fullmatch(request):
                        wrapped = True
                        clips.clear()
                    speech = asyncio.create_task(respond(request, utterance, bounds))
                else:
                    clips.clear()
                    speech = asyncio.create_task(converse(utterance, bounds))
            elif clips and not speech and status['sendingAudio'] and (first or now >= question_at):
                print('Озвучиваю представление' if first else f'Озвучиваю вопрос {spoken}', flush=True)
                turn.start_speaking()
                text, clip = clips.pop(0)
                speech = asyncio.create_task(intro(text, clip, not clips))
                spoken += 1
            try:
                await asyncio.wait_for(stop.event.wait(), timeout=0.2)
            except TimeoutError:
                pass
        return None
    finally:
        if speech:
            speech.cancel()
            await asyncio.gather(speech, return_exceptions=True)


async def stop_capture(page: Page) -> None:
    if not page.is_closed():
        try:
            await asyncio.wait_for(
                media_frame(page).evaluate('() => window.meetingMedia?.capture(false)'), timeout=2,
            )
        except (BrowserError, TimeoutError):
            pass


async def disconnect(page: Page) -> None:
    if not page.is_closed():
        try:
            control = await leave_control(page)
            if control:
                await control.click(timeout=1000)
        except BrowserError:
            pass
        try:
            await page.close()
        except BrowserError:
            if not page.is_closed():
                raise


async def record(page: Page, args, stop: Stop, meeting: Meeting, clips: list[tuple[str, bytes]],
                 stt: Deepgram, turn: Turn, service: Service) -> None:
    await page.context.expose_binding(
        'meetingPCM',
        lambda source, data: stt.feed(data) if source['page'] == page and source['frame'].url.startswith(ORIGIN + '/') else None,
    )
    await join_room(page, args, args.name, stop.event)
    print('Бот вошёл в Телемост', flush=True)
    folder = meeting.recording_folder(args.output, getattr(args, 'recording_id', None))
    error = None
    agent_segments = []
    try:
        with (folder / 'recording.wav').open('wb') as audio, wave.open(audio, 'wb') as wav:
            wav.setparams((1, 2, SAMPLE_RATE, 0, 'NONE', 'not compressed'))
            stt.record = wav_sink(wav, audio)
            async with AsyncExitStack() as stack:
                connected = False
                try:
                    await media_frame(page).evaluate('() => window.meetingMedia.capture(true)')
                    if not args.manual_join:
                        await enable_devices(page, camera=True)
                    try:
                        await stack.enter_async_context(stt)
                        connected = True
                    except (OSError, TimeoutError, RuntimeError, WebSocketException) as exc:
                        stt.error = stt.error or f'Deepgram недоступен ({type(exc).__name__})'
                    error = await watch_meeting(page, args, stop, stt, turn, clips, service, meeting, folder,
                                                agent_segments)
                except BrowserError:
                    if not page.is_closed():
                        error = 'Chromium потерял доступ к звуку встречи'
                finally:
                    stop.set()
                    await stop_capture(page)
                    await asyncio.gather(disconnect(page), *([stt.finish()] if connected else []))
    finally:
        stt.record = None
        error = error or stt.error
        if not stt.recorded_bytes:
            error = error or 'Входящего звука WebRTC не было'
        if not stt.segments:
            error = error or 'Deepgram не вернул распознанных реплик'
        elapsed = time.monotonic() - (stop.at or time.monotonic())
        meeting.save_transcript(args.output, [*stt.segments, *agent_segments], error=error, folder=folder,
                                ended_at=datetime.now(UTC) - timedelta(seconds=max(elapsed, 0)))
    print(f'Диаризованных фрагментов: {len(stt.segments)}. Расшифровка: {folder / "transcript.json"}', flush=True)
    if error:
        raise RuntimeError(error)
    output = await asyncio.to_thread(finalize, folder, ended_at=stop.at, service=service)
    print(f'Протокол: {output}\nЗаявка Telegram: {folder / "telegram-approval.json"}', flush=True)


async def play_guest(page: Page, args, stop: Stop) -> None:
    await join_room(page, args, args.name, stop.event)
    print('Тестовый гость вошёл в Телемост', flush=True)
    if not args.manual_join:
        await enable_devices(page, camera=False)
    try:
        await media_frame(page).wait_for_function('() => window.meetingMedia.status().sendingAudio', timeout=12_000)
    except BrowserError:
        await enable_devices(page, camera=False)
        for frame in page.frames:
            try:
                print('status', frame.url[:60], await frame.evaluate('() => window.meetingMedia && window.meetingMedia.status()'), flush=True)
            except BrowserError:
                pass
    await asyncio.sleep(args.delay)
    await speak(page, args.wav.read_bytes())
    try:
        await asyncio.wait_for(stop.event.wait(), timeout=args.tail)
    except TimeoutError:
        pass
    await disconnect(page)


async def browser_run(args) -> None:
    guest = args.command == 'guest'
    if guest:
        args.static = True
    script = portrait_script(args.avatar, args.static)
    stop = Stop()
    turn = Turn()
    if not guest:
        settings = Settings.load(demo=args.demo)
        service = Service(settings, load_profile(args.profile).id if args.profile else settings.dataset_profile)
        profile = service.profile
        today = service.today()
        args.output = args.output or settings.meeting_output
        meeting = Meeting(profile.id, args.title, today.isoformat(), tuple(dict.fromkeys(args.recipient)),
                          args.demo, args.leader_absent)
        stt = Deepgram(on_final=turn.final, keyterms=args.keyterm,
                       api_key=settings.env().get('DEEPGRAM_API_KEY'))
        args.leader = args.leader or (LEADER_NAME if profile.name == 'Иван Петров' else 'руководителя')
        try:
            clips = await asyncio.to_thread(prepare, args, meeting, args.leader)
        except (RuntimeError, OSError, ValueError) as exc:
            print(f'Вопросы и приветствие недоступны ({type(exc).__name__})', flush=True)
            clips = []
    flags = ['--use-fake-device-for-media-stream', '--autoplay-policy=no-user-gesture-required',
             '--disable-background-timer-throttling', '--disable-renderer-backgrounding',
             '--disable-backgrounding-occluded-windows', '--mute-audio']
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        with tempfile.TemporaryDirectory(prefix='meeting-camera-') as temporary:
            if args.static:
                video_file = Path(temporary) / 'portrait.y4m'
                still_camera(args.avatar, video_file)
                flags.append(f'--use-file-for-fake-video-capture={video_file}')
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    channel=None if args.chromium else 'chromium', executable_path=args.chromium,
                    headless=not args.headed, args=flags,
                )
                try:
                    context = await browser.new_context(locale='ru-RU', permissions=['camera', 'microphone'])
                    await context.add_init_script(script)
                    page = await context.new_page()
                    page.on('close', lambda _: stop.set())
                    if guest:
                        await play_guest(page, args, stop)
                    else:
                        await record(page, args, stop, meeting, clips, stt, turn, service)
                finally:
                    await browser.close()
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)


def add_browser_args(parser: argparse.ArgumentParser, *, name: str) -> None:
    parser.add_argument('url', type=room_url)
    parser.add_argument('--avatar', type=Path, required=True, help='Каталог предоставленных PNG-кадров')
    parser.add_argument('--name', default=name, help='Имя в списке участников')
    parser.add_argument('--join-timeout', type=float, default=90, help='Секунды ожидания входа')
    parser.add_argument('--headed', action='store_true')
    parser.add_argument('--manual-join', action='store_true', help='Нажатия при входе выполняет оператор')
    parser.add_argument('--chromium', type=Path, help='Путь к установленному Chromium или Chrome')


def main() -> int:
    parser = argparse.ArgumentParser(description='ИИ-агент на встрече в Яндекс Телемосте')
    commands = parser.add_subparsers(dest='command', required=True)
    run = commands.add_parser('run', help='Войти, озвучить вопросы и подготовить протокол')
    add_browser_args(run, name=AVATAR_NAME)
    run.add_argument('--profile', type=Path, help='Файл профиля из настроенного каталога')
    run.add_argument('--leader-absent', action='store_true', help='Агент участвует вместо руководителя')
    run.add_argument('--demo', action='store_true', help='Сохранять обещания и протокол в демо-состояние')
    run.add_argument('--recipient', action='append', default=[], help='Email участника для рассылки протокола')
    run.add_argument('--memory-db', type=Path, required=True)
    run.add_argument('--title', required=True, help='Тема встречи и ключ поиска прошлого протокола')
    run.add_argument('--leader', help='Имя руководителя в родительном падеже для приветствия')
    run.add_argument('--questions', type=int, choices=(1, 2, 3), default=2)
    run.add_argument('--pause', type=float, default=2.2, help='Секунды паузы до вопросов')
    run.add_argument('--seconds', type=float, default=0, help='Лимит встречи. 0 означает до выхода или Ctrl+C')
    run.add_argument('--static', action='store_true', help='Статичный портрет')
    run.add_argument('--piper-model', type=Path, help='Локальная модель Piper вместо Gemini TTS')
    run.add_argument('--keyterm', action='append', default=[], help='Термин или имя для Deepgram')
    run.add_argument('--output', type=Path)
    run.add_argument('--recording-id', help='ID каталога записи, 32 шестнадцатеричных символа')

    guest = commands.add_parser('guest', help='Озвучить тестовый WAV из отдельного браузера')
    add_browser_args(guest, name='Тестовый участник')
    guest.add_argument('--wav', type=Path, required=True)
    guest.add_argument('--delay', type=float, default=6)
    guest.add_argument('--tail', type=float, default=35)

    tts = commands.add_parser('tts', help='Синтезировать WAV и вывести время TTS')
    tts.add_argument('text', nargs='+', help='Реплики для последовательного замера')
    tts.add_argument('--wav', type=Path, required=True, help='Записать первую реплику в этот WAV')
    tts.add_argument('--piper-model', type=Path)

    retry = commands.add_parser('finalize', help='Повторить подготовку по сохранённой расшифровке')
    retry.add_argument('folder', type=Path)
    args = parser.parse_args()
    if args.command in ('run', 'guest') and args.manual_join and not args.headed:
        parser.error('--manual-join требует --headed')
    if args.command in ('run', 'guest') and args.join_timeout <= 0:
        parser.error('--join-timeout должен быть больше нуля')
    if args.command == 'run' and (args.pause <= 0 or args.seconds < 0):
        parser.error('--pause должен быть больше нуля, --seconds не может быть отрицательным')
    if args.command == 'run' and args.recording_id and not re.fullmatch('[0-9a-f]{32}', args.recording_id):
        parser.error('Некорректный --recording-id')
    if args.command == 'run' and any(not ADDRESS.fullmatch(address) for address in args.recipient):
        parser.error('Укажите действительный email в --recipient.')
    if args.command == 'guest' and (args.delay < 0 or args.tail < 0):
        parser.error('--delay и --tail не могут быть отрицательными')
    try:
        if args.command == 'tts':
            voice = Voice(args.piper_model)
            for index, phrase in enumerate(args.text):
                wav = voice.say(phrase)
                if index == 0:
                    args.wav.write_bytes(wav)
        elif args.command == 'finalize':
            meeting = json.loads((args.folder / 'transcript.json').read_text(encoding='utf-8'))['meeting']
            service = Service(Settings.load(demo=meeting.get('demo', False)), meeting['profile_id'])
            print(finalize(args.folder, service=service))
        else:
            asyncio.run(browser_run(args))
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, BrowserError, WebSocketException) as exc:
        print(f'Ошибка: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
