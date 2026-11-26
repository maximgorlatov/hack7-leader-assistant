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
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont, ImageOps
from playwright.async_api import Error as BrowserError
from playwright.async_api import Page, async_playwright
from websockets.exceptions import WebSocketException

from .embeddings import HashEmbeddings
from .memory import Memory
from .meeting_protocol import Meeting, finalize
from .meeting_services import Deepgram, Voice, gemini_key
from .models import DEFAULT_PROFILE
from .profile import load_profile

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
WAKE_WORD = re.compile(r'\bпомощник\b', re.I)
REFERENCES = re.compile(r'\s+⟨s\d+(?:, s\d+)*⟩')
ENABLE_MICROPHONE = re.compile(r'^Включить микрофон$', re.I)
ENABLE_CAMERA = re.compile(r'^Включить камеру$', re.I)


def portrait(directory: Path, name: str) -> Image.Image:
    with Image.open(directory / f'{name}.png') as image:
        return ImageOps.fit(image.convert('RGB'), (360, 360), Image.Resampling.LANCZOS)


def portrait_script(directory: Path, static: bool) -> str:
    portraits = []
    for name in () if static else FRAMES:
        compressed = io.BytesIO()
        portrait(directory, name).save(compressed, 'JPEG', quality=90)
        portraits.append(base64.b64encode(compressed.getvalue()).decode('ascii'))
    options = json.dumps({'origin': ORIGIN, 'frames': portraits, 'static': static})
    js = Path(__file__).with_name('meeting_media.js').read_text(encoding='utf-8')
    return f'({js})({options})'


def still_camera(directory: Path, output: Path) -> None:
    frame = Image.new('RGB', (640, 360), '#202936')
    frame.paste(portrait(directory, FRAMES[0]), (140, 0))
    draw = ImageDraw.Draw(frame)
    draw.rectangle((18, 310, 188, 344), fill='#132033')
    font = ImageFont.truetype('DejaVuSans-Bold.ttf', 16)
    draw.text((30, 315), 'ИИ-помощник', font=font, fill='white')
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


async def leave_control(page: Page):
    return await visible(buttons(page, LEAVE))


async def join_room(page: Page, args, name: str, stopped: asyncio.Event) -> None:
    response = await page.goto(args.url, wait_until='domcontentloaded', timeout=30_000)
    if response is not None and response.status >= 400:
        raise RuntimeError(f'Телемост вернул HTTP {response.status}')
    deadline = time.monotonic() + args.join_timeout
    click_after = 0.0
    while not stopped.is_set() and time.monotonic() < deadline:
        if await leave_control(page):
            await page.evaluate('() => window.meetingMedia.ready()')
            return
        if error := await visible((page.get_by_text(ROOM_ERROR),)):
            raise RuntimeError(f'Телемост: {await error.inner_text()}')
        if args.manual_join or time.monotonic() < click_after:
            await asyncio.sleep(0.25)
            continue
        name_field = await visible((
            page.get_by_role('textbox', name=re.compile(r'имя|как вас зовут', re.I)),
            page.get_by_placeholder(re.compile(r'имя|гость', re.I)),
            page.locator('input[autocomplete="name"], input[name="name"], input[value="Гость"]'),
        ))
        if name_field and await name_field.is_editable() and await name_field.input_value() != name:
            await name_field.fill(name, timeout=2000)
        control = await visible((*buttons(page, CONTINUE), *buttons(page, JOIN)))
        if control and await control.is_enabled():
            try:
                await control.click(timeout=1800)
            except BrowserError:
                # Telemost can replace the pre-join controls during device setup.
                if page.is_closed():
                    raise
            click_after = time.monotonic() + 1.8
        await asyncio.sleep(0.25)
    raise RuntimeError('Вход остановлен или истёк таймаут. Для ручного входа используйте --headed --manual-join.')


async def speak(page: Page, wav: bytes) -> None:
    await page.evaluate('wav => window.meetingMedia.speak(wav)', base64.b64encode(wav).decode('ascii'))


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
        self.heard = False
        self.addressed = False
        self.ignore_until = 0.0

    def hear(self, text: str) -> None:
        if time.monotonic() >= self.ignore_until:
            self.heard = True
            self.addressed |= bool(WAKE_WORD.search(text))

    def start_speaking(self) -> None:
        self.ignore_until = float('inf')

    def end_speaking(self) -> None:
        self.ignore_until = time.monotonic() + 0.8


def prepare(args, meeting: Meeting, leader: str) -> list[bytes]:
    with Memory(args.memory_db, HashEmbeddings()) as memory:
        questions = memory.for_profile(meeting.profile_id).prep_questions(
            meeting.title, before=date.fromisoformat(meeting.day),
        )[:args.questions]
    print(f'Вопросов из предыдущего протокола: {len(questions)}', flush=True)
    if not questions:
        print('Подходящий прошлый протокол не найден. Проверьте заголовок встречи и индекс памяти.', flush=True)
    voice = Voice(args.piper_model)
    greeting = f'Здравствуйте, я ИИ-помощник {leader}, веду протокол.'
    return [voice.say(text) for text in [greeting, *(REFERENCES.sub('', q.question) for q in questions)]]


async def watch_meeting(page: Page, args, stop: Stop, stt: Deepgram,
                        turn: Turn, clips: list[bytes]) -> str | None:
    started = time.monotonic()
    deadline = started + args.seconds if args.seconds else float('inf')
    absent_at = None
    speech = None
    question_at = started
    audio_announced = False
    video_announced = False
    spoken = 0
    try:
        while not stop.event.is_set():
            now = time.monotonic()
            if now >= deadline:
                stop.set(deadline)
                break
            if stt.error:
                return stt.error
            if await visible((page.get_by_text(ROOM_ERROR),)):
                stop.set()
                break
            if await leave_control(page):
                absent_at = None
            else:
                absent_at = absent_at or now
                if now - absent_at >= 3:
                    stop.set(absent_at)
                    break
            status = await page.evaluate('() => window.meetingMedia.status()')
            if status['error']:
                return status['error']
            if status['sendingAudio'] and not audio_announced:
                print('Виртуальный микрофон подключён к WebRTC', flush=True)
                audio_announced = True
            if status['sendingVideo'] and not video_announced:
                print('Камера аватара подключена к WebRTC', flush=True)
                video_announced = True
            if speech and speech.done():
                await speech
                speech = None
                turn.end_speaking()
                question_at = time.monotonic() + 1.5
            quiet_ms = min(950, args.pause * 1000) if turn.addressed else args.pause * 1000
            first = spoken == 0
            ask = turn.heard and now >= question_at and status['quietMs'] >= quiet_ms
            if clips and not speech and status['sendingAudio'] and (first or ask):
                print('Озвучиваю представление' if first else f'Озвучиваю вопрос {spoken}', flush=True)
                turn.start_speaking()
                speech = asyncio.create_task(speak(page, clips.pop(0)))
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
                page.evaluate('() => window.meetingMedia?.capture(false)'), timeout=2,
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


async def record(page: Page, args, stop: Stop, meeting: Meeting, clips: list[bytes],
                 stt: Deepgram, turn: Turn) -> None:
    await page.context.expose_binding(
        'meetingPCM',
        lambda source, data: stt.feed(data) if source['page'] == page and source['frame'].url.startswith(ORIGIN + '/') else None,
    )
    await join_room(page, args, args.name, stop.event)
    print('Бот вошёл в Телемост', flush=True)
    async with stt:
        error = None
        try:
            await page.evaluate('() => window.meetingMedia.capture(true)')
            if not args.manual_join:
                await enable_devices(page, camera=True)
            error = await watch_meeting(page, args, stop, stt, turn, clips)
        except BrowserError:
            if not page.is_closed():
                error = 'Chromium потерял доступ к звуку встречи'
        finally:
            stop.set()
            await stop_capture(page)
            await asyncio.gather(disconnect(page), stt.finish())

    error = error or stt.error
    if not stt.audio_bytes:
        error = error or 'Входящего звука WebRTC не было'
    if not stt.segments:
        error = error or 'Deepgram не вернул распознанных реплик'
    folder = meeting.save_transcript(args.output, stt.segments, error=error)
    print(f'Диаризованных фрагментов: {len(stt.segments)}. Расшифровка: {folder / "transcript.json"}', flush=True)
    if error:
        raise RuntimeError(error)
    output = await asyncio.to_thread(finalize, folder, ended_at=stop.at)
    print(f'Протокол: {output}\nЗаявка Telegram: {folder / "telegram-approval.json"}', flush=True)


async def play_guest(page: Page, args, stop: Stop) -> None:
    await join_room(page, args, args.name, stop.event)
    print('Тестовый гость вошёл в Телемост', flush=True)
    if not args.manual_join:
        await enable_devices(page, camera=False)
    await page.wait_for_function('() => window.meetingMedia.status().sendingAudio', timeout=20_000)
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
        profile = load_profile(args.profile)
        today = datetime.now(ZoneInfo('Europe/Moscow')).date()
        meeting = Meeting(profile.id, args.title, today.isoformat())
        stt = Deepgram(on_speech=turn.hear, keyterms=args.keyterm)
        gemini_key()  # Also required for the protocol when Piper is used for voice.
        leader = args.leader or ('Ивана' if profile.name.split()[0] == 'Иван' else 'руководителя')
        clips = await asyncio.to_thread(prepare, args, meeting, leader)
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
                        await record(page, args, stop, meeting, clips, stt, turn)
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
    parser = argparse.ArgumentParser(description='ИИ-помощник на встрече в Яндекс Телемосте')
    commands = parser.add_subparsers(dest='command', required=True)
    run = commands.add_parser('run', help='Войти, озвучить вопросы и подготовить протокол')
    add_browser_args(run, name='ИИ-помощник')
    run.add_argument('--profile', type=Path, default=DEFAULT_PROFILE)
    run.add_argument('--memory-db', type=Path, required=True)
    run.add_argument('--title', required=True, help='Тема встречи и ключ поиска прошлого протокола')
    run.add_argument('--leader', help='Имя руководителя в родительном падеже для приветствия')
    run.add_argument('--questions', type=int, choices=(1, 2, 3), default=2)
    run.add_argument('--pause', type=float, default=2.2, help='Секунды паузы до вопросов')
    run.add_argument('--seconds', type=float, default=0, help='Лимит встречи. 0 означает до выхода или Ctrl+C')
    run.add_argument('--static', action='store_true', help='Статичный портрет')
    run.add_argument('--piper-model', type=Path, help='Локальная модель Piper вместо Gemini TTS')
    run.add_argument('--keyterm', action='append', default=[], help='Термин или имя для Deepgram')
    run.add_argument('--output', type=Path, default=Path('meeting-output'))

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
            print(finalize(args.folder))
        else:
            asyncio.run(browser_run(args))
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, BrowserError, WebSocketException) as exc:
        print(f'Ошибка: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
