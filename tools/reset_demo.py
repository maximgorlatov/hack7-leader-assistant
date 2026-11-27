"""Демо в исходное перед новым дублем — одной командой.

Что делает (по порядку):
1. останавливает агента во встрече, если он ещё в звонке (юниты hack7-take-*);
2. ящик Ивана: 10 засеянных писем снова непрочитанные, наши ответы убраны (tools/reset_inbox.py);
3. Google Календарь: убирает всё, что поставил бот; план дня — исходный, не утверждён;
4. база бота: стирает поручения, напоминания, встречи и протоколы прошлых дублей
   (всё, что родилось из живых встреч, `leader-absent:*`). История из набора заказчика остаётся;
5. записи встреч: заявки протоколов дублей помечаются разобранными (иначе бот выложит их заново);
6. Telegram: удаляет сообщения дублей в демо-группе (всё после исходной истории, темы не трогает);
7. запускает бота (на время чистки он остановлен).

Запуск из каталога app:  .venv/bin/python tools/reset_demo.py [--dry-run] [--keep-telegram]
После него в «Почте» — /reset_mail_demo, в «Плане на день» — /plan.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Сообщения 1..78 демо-группы — исходная история (темы, закреплённый план, история набора заказчика).
HISTORY_LAST = 78
TAKE_SOURCE = 'leader-absent:'
TASK_PREFIX = 'voice-task:'


def take_rows(db) -> dict[str, list]:
    """Что в базе осталось от живых встреч-дублей."""
    protocols = [row[0] for row in db.execute('SELECT id FROM drafts WHERE source LIKE ?', (TAKE_SOURCE + '%',))]
    marks = ','.join('?' * len(protocols)) or 'NULL'
    found = {'drafts': protocols}
    queries = {
        'voice_plans': (f'SELECT protocol FROM voice_plans WHERE protocol IN ({marks})', protocols),
        'voice_protocol_messages': (f'SELECT message FROM voice_protocol_messages WHERE protocol IN ({marks})', protocols),
        'voice_deliveries': ('SELECT task FROM voice_deliveries WHERE task LIKE ?', [TASK_PREFIX + '%']),
        'voice_reply_targets': ('SELECT task FROM voice_reply_targets WHERE task LIKE ?', [TASK_PREFIX + '%']),
        'followup_tasks': ('SELECT task_id FROM followup_tasks WHERE task_id LIKE ?', [TASK_PREFIX + '%']),
        'followup_outbox': ('SELECT id FROM followup_outbox WHERE task_id LIKE ?', [TASK_PREFIX + '%']),
        'assignment_mentions': ("SELECT task_id FROM assignment_mentions WHERE file LIKE 'telegram/voice-assignments-%'", []),
        'assignment_protocols': ("SELECT file FROM assignment_protocols WHERE file LIKE 'telegram/voice-assignments-%'", []),
        'protocol_telegram_deliveries': (f'SELECT draft_id FROM protocol_telegram_deliveries WHERE draft_id IN ({marks})',
                                         protocols),
        'employee_messages': ('SELECT id FROM employee_messages', []),
        'artifacts': ("SELECT key FROM artifacts WHERE key LIKE 'voice:%' OR key LIKE 'voice-task:%' "
                      "OR kind='followup_reminder'", []),
    }
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, (query, args) in queries.items():
        if table in tables:
            found[table] = [row[0] for row in db.execute(query, args)]
    if 'voice_telegram_receipts' in tables:
        found['voice_telegram_receipts'] = [row[0] for row in db.execute(
            f"SELECT item FROM voice_telegram_receipts WHERE item IN ({marks})", protocols)]
    return found


def clean_takes(service, *, dry_run: bool) -> dict[str, int]:
    with service.database() as db:
        found = take_rows(db)
        if dry_run:
            return {table: len(rows) for table, rows in found.items()}
        protocols = found['drafts']
        marks = ','.join('?' * len(protocols)) or 'NULL'
        with db:
            db.execute('BEGIN IMMEDIATE')
            for statement, args in (
                (f'DELETE FROM voice_plans WHERE protocol IN ({marks})', protocols),
                (f'DELETE FROM voice_protocol_messages WHERE protocol IN ({marks})', protocols),
                (f'DELETE FROM voice_telegram_receipts WHERE item IN ({marks})', protocols),
                ('DELETE FROM voice_deliveries WHERE task LIKE ?', [TASK_PREFIX + '%']),
                ('DELETE FROM voice_reply_targets WHERE task LIKE ?', [TASK_PREFIX + '%']),
                ('DELETE FROM followup_outbox WHERE task_id LIKE ?', [TASK_PREFIX + '%']),
                ('DELETE FROM followup_tasks WHERE task_id LIKE ?', [TASK_PREFIX + '%']),
                ("DELETE FROM assignment_mentions WHERE file LIKE 'telegram/voice-assignments-%'", []),
                ("DELETE FROM assignment_protocols WHERE file LIKE 'telegram/voice-assignments-%'", []),
                (f'DELETE FROM protocol_telegram_deliveries WHERE draft_id IN ({marks})', protocols),
                ("DELETE FROM artifacts WHERE key LIKE 'voice:%' OR key LIKE 'voice-task:%' "
                 "OR kind='followup_reminder'", []),
                ('DELETE FROM employee_messages', []),
                (f'DELETE FROM drafts WHERE id IN ({marks})', protocols),
            ):
                try:
                    db.execute(statement, args)
                except Exception as exc:  # таблицы может не быть в старой базе
                    if 'no such table' not in str(exc):
                        raise
        return {table: len(rows) for table, rows in found.items()}


def retire_meeting_requests(output: Path, *, dry_run: bool) -> int:
    """Заявки протоколов прошлых дублей: без этого бот после чистки базы выкладывает их заново.

    Файл не удаляется, а переименовывается в telegram-approval.reset.json — запись встречи остаётся.
    """
    found = []
    for request in sorted(output.glob('*/telegram-approval.json')):
        try:
            data = json.loads(request.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if data.get('demo') is True:
            found.append(request)
    if not dry_run:
        for request in found:
            request.rename(request.with_name('telegram-approval.reset.json'))
    return len(found)


def clean_telegram(settings, workspace_file: Path, *, dry_run: bool) -> str:
    token = settings.dotenv().get('TELEGRAM_BOT_TOKEN')
    data = json.loads(workspace_file.read_text(encoding='utf-8'))
    chat = int(data['chat_id'])
    keep = {int(x) for x in data.get('topics', {}).values()}
    team_file = ROOT / '.runtime' / f'telegram-team-{chat}.json'
    try:
        team = json.loads(team_file.read_text(encoding='utf-8'))
        keep.add(int(team if isinstance(team, int) else next(iter(team.values())) if isinstance(team, dict) else team))
    except (OSError, ValueError, TypeError, StopIteration):
        pass
    keep.add(HISTORY_LAST)

    def api(method: str, **payload):
        request = urllib.request.Request(f'https://api.telegram.org/bot{token}/{method}',
                                         json.dumps(payload).encode(), {'Content-Type': 'application/json'})
        try:
            return json.loads(urllib.request.urlopen(request, timeout=30).read())
        except urllib.error.HTTPError as exc:
            return json.loads(exc.read())

    if dry_run:
        return 'Telegram: пропущено (--dry-run)'
    probe = api('sendMessage', chat_id=chat, text='.', disable_notification=True)['result']['message_id']
    ids = [i for i in range(HISTORY_LAST + 1, probe + 1) if i not in keep]
    results = [api('deleteMessages', chat_id=chat, message_ids=ids[k:k + 100]).get('ok') for k in range(0, len(ids), 100)]
    return f'Telegram: удалено сообщений {len(ids)} ({"ок" if all(results) else "не всё"})'


def start_bot() -> None:
    """Бот живёт во временной службе systemd: после остановки её нет, поэтому заводим заново."""
    if subprocess.run(['systemctl', 'is-active', '--quiet', 'hack7-bot']).returncode == 0:
        return
    subprocess.run(['sudo', '-n', 'systemctl', 'reset-failed', 'hack7-bot'], check=False, capture_output=True)
    subprocess.run(['sudo', '-n', 'systemd-run', '--unit=hack7-bot', '--uid=max', '--gid=max',
                    f'-p', f'WorkingDirectory={ROOT}', '-p', 'Nice=5', '-E', 'HOME=/home/max',
                    '-E', 'PATH=/home/max/.local/bin:/usr/local/bin:/usr/bin:/bin',
                    str(ROOT / 'run_bot.sh'), '--demo'], check=False)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description='Демо в исходное перед дублем.')
    parser.add_argument('--dry-run', action='store_true', help='Только показать, что будет убрано.')
    parser.add_argument('--keep-telegram', action='store_true', help='Не трогать сообщения в группе.')
    parser.add_argument('--no-restart', action='store_true', help='Не перезапускать бота.')
    args = parser.parse_args(argv)
    import os
    os.chdir(ROOT)  # план дня и календарь хранят состояние в .runtime относительно app

    from assistant.service import Service
    from assistant.settings import Settings

    settings = Settings.load(ROOT / '.env', demo=True)
    if not args.dry_run:
        units = subprocess.run(['systemctl', 'list-units', 'hack7-take*', '--no-legend', '--state=active'],
                               capture_output=True, text=True).stdout.split()
        for unit in (u for u in units if u.startswith('hack7-take')):
            subprocess.run(['sudo', '-n', 'systemctl', 'stop', unit], check=False)
        for attempt in range(3):  # Яндекс иногда рвёт IMAP на CAPABILITY — повторяем
            if subprocess.run([sys.executable, str(ROOT / 'tools' / 'reset_inbox.py')], cwd=ROOT).returncode == 0:
                break
            print(f'Ящик: попытка {attempt + 1} не удалась, повторяю')
            time.sleep(5)
        from assistant import demo_dayplan
        print('Google: убрано событий бота', demo_dayplan.clear_google())
        demo_dayplan.reset()
        print('План дня: исходный, не утверждён')
    if not args.no_restart and not args.dry_run:
        # Останавливаем бота до чистки: иначе он успеет заново выложить протоколы из записей встреч.
        subprocess.run(['sudo', '-n', 'systemctl', 'stop', 'hack7-bot'], check=False)
    print('Записи встреч: заявок протоколов убрано',
          retire_meeting_requests(Path(settings.meeting_output), dry_run=args.dry_run))
    counts = clean_takes(Service(settings, settings.dataset_profile), dry_run=args.dry_run)
    print('База:', ', '.join(f'{table} {count}' for table, count in counts.items() if count) or 'хвостов нет')
    if not args.keep_telegram and settings.topics:
        print(clean_telegram(settings, Path(settings.topics), dry_run=args.dry_run))
    if not args.dry_run and not args.no_restart:
        start_bot()
        print('Бот запущен')
    print('Перед дублем: «Почта» → /reset_mail_demo, «План на день» → /plan')


if __name__ == '__main__':
    main()
