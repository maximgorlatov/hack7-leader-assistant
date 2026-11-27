"""Проверить готовность к съёмке без запуска служб и отправки сообщений."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent

ROOT = Path(__file__).resolve().parent
IMPORTS = dedent("""
    from importlib import import_module
    from pkgutil import walk_packages

    import assistant
    for name in ('seed_history', 'check_yandex', 'rehearsal_check'):
        import_module(name)
    modules = list(walk_packages(assistant.__path__, prefix='assistant.'))
    for module in modules:
        import_module(module.name)
    print(f'Модулей приложения: {len(modules)}')
""")


def run_command(*args: str, env: dict[str, str], cwd: Path = ROOT,
                timeout: int = 120, summary_lines: int = 1) -> str:
    completed = subprocess.run(
        [sys.executable, '-B', *args], cwd=cwd, env=env, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout,
    )
    lines = completed.stdout.strip().splitlines()
    if completed.returncode:
        raise RuntimeError('\n'.join(lines[-12:]) or f'Код выхода {completed.returncode}')
    return ' · '.join(lines[-summary_lines:])


def check_tests(scratch: Path, env: dict[str, str]) -> str:
    # Some tests use relative default Settings paths. Give them a cwd without production state or dotenv.
    workspace = scratch / 'tests-workspace'
    workspace.mkdir()
    for name in ('assistant', 'profiles', 'tests', 'pyproject.toml', 'topics_group.json',
                 'seed_history.py', 'check_yandex.py'):
        (workspace / name).symlink_to(ROOT / name)
    return run_command('-m', 'pytest', '-q', '-p', 'no:cacheprovider', '--basetemp', str(scratch / 'pytest'),
                       cwd=workspace, env=env, timeout=240)


def offline_draft(transcript: dict) -> dict:
    turns = [segment for segment in transcript['segments'] if segment['text'].strip()]
    if not turns:
        raise ValueError('В расшифровке нет текста')
    first = turns[0]
    return {
        'summary': first['text'],
        'agreements': [], 'tasks': [], 'risks': [], 'followups': [],
        'open_questions': [{'text': turn['text'], 'sources': [turn['id']]}
                           for turn in turns if turn['text'].rstrip().endswith('?')][:3],
    }


def check_protocol(meeting_output: Path, scratch: Path) -> str:
    from assistant.meeting_protocol import finalize
    from assistant.protocols import parse_protocol

    folders = [path for path in meeting_output.iterdir() if path.is_dir() and (
        re.fullmatch(r'[0-9a-f]{32}', path.name) or (path / 'transcript.json').is_file()
    )]
    if not folders:
        raise ValueError(f'В папке {meeting_output} нет встреч')
    def captured_at(folder: Path) -> tuple[int, str]:
        try:
            stat = (folder / 'transcript.json').stat()
        except (FileNotFoundError, PermissionError):
            stat = folder.stat()
        return stat.st_mtime_ns, folder.name

    latest = max(folders, key=captured_at)
    target = scratch / latest.name
    target.mkdir()
    shutil.copyfile(latest / 'transcript.json', target / 'transcript.json')
    if (latest / 'dialog.txt').is_file():
        shutil.copyfile(latest / 'dialog.txt', target / 'dialog.txt')
    result = finalize(target, ended_at=time.monotonic(), draft_builder=offline_draft)
    text = result.read_text(encoding='utf-8')
    protocol = parse_protocol(text, str(result))
    outbox = json.loads((target / 'telegram-approval.json').read_text(encoding='utf-8'))
    if outbox['protocol'] != text or protocol.day is None or outbox['date'] != protocol.day.isoformat():
        raise ValueError('Протокол и заявка на утверждение расходятся')
    if not (outbox['recipients'] or outbox['leader_absent']):
        raise ValueError(f'Встреча {latest.name}: протокол собран, для утверждения нужен --recipient')
    duration = json.loads((target / 'metrics.json').read_text(encoding='utf-8'))['end_to_protocol_seconds']
    return f'{latest.name}, {protocol.day:%d.%m.%Y}, протокол и заявка собраны локально · {duration:.3f} с офлайн'


def check(label: str, action: Callable[[], str]) -> bool:
    try:
        detail = action()
    except (ImportError, OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f'НЕ ГОТОВО · {label}', flush=True)
        if str(exc):
            print('  ' + str(exc).replace('\n', '\n  '), flush=True)
        return False
    print(f'ГОТОВО · {label}' + (f' · {detail}' if detail else ''), flush=True)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file', type=Path, default=Path(os.devnull),
                        help='Отдельный файл настроек. По умолчанию используются переменные окружения.')
    parser.add_argument('--meeting-output', type=Path,
                        help='Каталог записей. По умолчанию ASSISTANT_MEETING_OUTPUT или meeting-output.')
    parser.add_argument('--offline', action='store_true', help='Пропустить сетевую проверку Яндекса.')
    args = parser.parse_args()
    config = args.env_file.resolve()
    os.chdir(ROOT)
    with TemporaryDirectory(prefix='.rehearsal-', dir=ROOT) as temporary:
        scratch = Path(temporary)
        env = dict(os.environ, TMPDIR=str(scratch), PYTHONDONTWRITEBYTECODE='1')
        test_env = {key: value for key, value in env.items()
                    if not key.startswith(('ASSISTANT_', 'MODEL_', 'DEEPGRAM_', 'SPEECHKIT_',
                                           'TELEGRAM_', 'WEB_', 'MEETING_MODEL_', 'GEMINI_', 'CHAT_PROVIDER', 'CLAUDE_', 'CODEX_LIB_PATH'))
                    and key != 'RECORDER_CHROMIUM'}

        def protocol() -> str:
            from assistant.settings import Settings

            if args.offline and args.meeting_output is None:
                from assistant.dates import moscow_today
                from assistant.meeting_protocol import Meeting
                from assistant.meeting_services import Segment

                output = scratch / 'offline-meeting-output'
                meeting = Meeting('p01', 'Проверка протокола', moscow_today().isoformat(),
                                  demo=True, leader_absent=True)
                meeting.save_transcript(output, [Segment(0, 0, 2, 'Сверим прогноз?')], error=None)
            else:
                output = args.meeting_output or Settings.load(config, demo=True).meeting_output
            return check_protocol(output, scratch)

        results = [
            check('Импорт модулей', lambda: run_command('-c', IMPORTS, env=test_env, timeout=30)),
            check('Тесты без браузера', lambda: check_tests(scratch, test_env)),
            check('История Telegram в dry-run', lambda: run_command(
                '-m', 'seed_history', '--dry-run', '--env-file', str(config), env=env)),
            check('Сборка протокола из последней встречи', protocol),
        ]
        if not args.offline:
            results.append(check('Подключение к Яндексу, только чтение', lambda: run_command(
                'check_yandex.py', '--env-file', str(config), '--summary-only', env=env, summary_lines=3)))
    print('\nИТОГ · ' + ('ГОТОВО' if all(results) else 'НЕ ГОТОВО'))
    return int(not all(results))


if __name__ == '__main__':
    raise SystemExit(main())
