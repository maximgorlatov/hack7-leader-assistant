from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

from .bot import metrics_text
from .demo_data import CUSTOMER_DEMO_DAY, DemoData
from .metrics import ru_number
from .profile_store import atomic_write
from .protocols import parse_protocol
from .service import Service
from .settings import Settings

OLD = 'дорожную карту'
NEW = 'план работ'


class DemoClock:
    def __init__(self, instant: datetime, *, fixed: bool = False) -> None:
        self.fixed = fixed
        self.advance(instant)

    def advance(self, instant: datetime) -> None:
        self.instant, self.anchor = instant, monotonic()

    def __call__(self) -> datetime:
        if self.fixed:
            return self.instant
        return self.instant + timedelta(seconds=monotonic() - self.anchor)


def demo_summary(dataset: Path) -> tuple[str, str]:
    sources = (dataset.parent / 'protocols').rglob('07-14*Summary.txt')
    source = next(sources, None)
    if source is not None:
        lines = source.read_text(encoding='utf-8-sig').splitlines()
        excerpt = next((line for line in lines if OLD in line), None)
        if excerpt:
            return 'Архитектура проекта · фрагмент протокола заказчика', excerpt
    return 'Архитектура проекта · сценарий', f'- Команда подготовит {OLD} на следующую встречу.'


def run_day(settings: Settings, *, pause: float = 4, manual: bool = False,
            replay_day: date | None = None) -> dict:
    def show(text: str) -> None:
        print(text, flush=True)

    settings = settings.active()
    initial = Service(settings, settings.dataset_profile)
    zone = initial.profile.timezone
    today = replay_day or initial.today()

    def stage(hour: int, minute: int = 0, day=today) -> datetime:
        return datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)

    fixed = replay_day is not None
    if fixed:
        atomic_write(settings.state / 'replay-day', replay_day.isoformat().encode('ascii'))
    clock = DemoClock(stage(8, 30), fixed=fixed)
    service = Service(settings, initial.profile.id, clock=clock, demo_day=replay_day)
    profile = service.profile
    synthetic = service.dataset_view().is_synthetic
    recurring_owner, closed_owner, first_owner = 'Алексей Новиков', 'Ольга Смирнова', 'Анна Волкова'
    if synthetic:
        title, excerpt = 'Пробная партия светильников', f'- Команда подготовит {OLD} для выпуска пробной партии.'
        recurring_owner, closed_owner, first_owner = 'Глеб Искров', 'Мира Листова', 'Нина Берестова'
    else:
        title, excerpt = demo_summary(service.dataset)
    recurring = 'Сверить прогноз продаж SMB'
    earlier = today - timedelta(days=1)
    closed = 'Согласовать набор показателей'
    history = f'Планирование SMB\n## Поручения\n- [ ] {recurring_owner}: {recurring}\n- [ ] {closed_owner}: {closed}'
    second = f'Итоги SMB\n## Поручения\n- [x] {closed_owner}: {closed}'
    with service.registry() as registry:
        registry.approve(parse_protocol(history, 'demo/history-1', meeting_day=earlier - timedelta(days=2)))
        registry.approve(parse_protocol(second, 'demo/history-2', meeting_day=earlier))

    show(f'{profile.name} · демо 08:30–17:30 · {profile.timezone}')
    show(f'Файлы прогона: {service.directory}')
    plan, _ = service.plan()
    show(f'08:30  Утренний план · {len(plan.meetings)} встреч, {len(plan.approvals)} писем на решение, '
         f'{len(plan.leader_tasks)} открытых задач руководителя.')
    for task in plan.leader_tasks:
        show(f'       {task.title}')
    sleep(pause)

    clock.advance(stage(9, 50))
    new = service.ingest()
    show(f'09:50  Разбор входящих · новых писем {new}.')
    sleep(pause)

    clock.advance(stage(11))
    ended = clock()
    show(f'11:00  Встреча завершена · {title}')
    sleep(pause)
    if fixed:
        clock.advance(ended + timedelta(seconds=pause))
    tomorrow = today + timedelta(days=1)
    first = 'Подготовить сводку по требованиям'
    protocol = (f'{title}\n\n## Обсудили\n{excerpt}\n\n## Поручения\n'
                f'- [ ] {recurring_owner}: {recurring}; срок: {tomorrow}\n'
                f'- [ ] {first_owner}: {first}; срок: {today}\n\n'
                f'Встреча: {tomorrow}T11:00 | {tomorrow}T11:30 | Сверка архитектуры')
    recipients = ('p04@company.example', 'p07@company.example')
    draft = service.stage_protocol('demo-architecture', protocol, ended, recipients,
                                   scenario_pause=pause if fixed else None)
    show(f'       Черновик #{draft.id} готов · {service.metrics()["protocol_seconds"]:g} с после завершения.')
    if manual:
        show(f'       Telegram: «Править», отправьте «{OLD} => {NEW}», затем «Утвердить». Ожидание до 75 с.')
        deadline = monotonic() + 75
        while any(item.id == draft.id for item in service.drafts()):
            if monotonic() >= deadline:
                raise ValueError('Время ожидания исчерпано. Черновик сохранён для утверждения в Telegram.')
            sleep(1)
    else:
        sleep(pause)
        draft, rule = service.edit_protocol(draft.id, draft.revision, f'{OLD} => {NEW}')
        show(f'       Правка руководителя в сценарии · {rule}')
        sleep(pause)
        if fixed:
            clock.advance(stage(11, 5))
        approved = service.approve_protocol(draft.id, draft.revision,
                                            deliver_calendar=not synthetic and replay_day is None)
        show(f'11:05  {approved}')

    clock.advance(stage(16))
    with service.registry() as registry:
        task = next((task for task in registry.assignments(today) if task.title == first), None)
        if task:
            registry.close(task.id, today)
    show(f'16:00  Контроль сроков · уведомлений в Outlook-очереди {service.remind()}.')
    sleep(pause)

    clock.advance(stage(17))
    ended = clock()
    sleep(pause)
    if fixed:
        clock.advance(ended + timedelta(seconds=pause))
    next_draft = service.stage_protocol('demo-followup', f'Сверка формулировок\n{excerpt}', ended, recipients,
                                        scenario_pause=pause if fixed else None)
    if NEW in next_draft.body:
        show(f'17:00  Следующий черновик уже использует «{NEW}».')
    if not manual:
        show(f'       Черновик #{next_draft.id} оставлен на утверждение.')
    # Дочитываем письма, которые пришли после последнего шага сценария.
    end_of_replay = today + timedelta(days=3)
    service.ingest(stage(23, 59, end_of_replay))
    if synthetic:
        metrics = service.metrics(today)
        show('\nСрез синтетического примера')
        show(metrics_text(metrics))
    elif replay_day is None:
        metrics = service.metrics(end_of_replay, since=earlier)
        show('\nСрез архива заказчика')
        show(metrics_text(metrics, legacy=True))
    else:
        metrics = service.metrics(today)
        hours = ru_number(metrics['hours'])
        show(f'\nСрез недели заказчика · {metrics["mail_autonomous"]} из {metrics["mail_total"]} писем '
             f'без руководителя · {hours} ч')
    return metrics


def new_run(config: Settings) -> Settings:
    run = config.state / f'run-{uuid4().hex[:12]}'
    run.mkdir(parents=True)
    atomic_write(config.state / 'active-run', run.name.encode('ascii'))
    return replace(config, state=run)


def main() -> None:
    parser = argparse.ArgumentParser(description='Ускоренный день руководителя')
    parser.add_argument('--web', action='store_true', help='Запустить стенд на 127.0.0.1:18081')
    parser.add_argument('--manual', action='store_true', help='Ожидать ручной правки и утверждения в Telegram')
    args = parser.parse_args()
    config = Settings.load(demo=True)
    if args.manual and config.dataset_profile not in config.chats().values():
        parser.error('Для --manual привяжите личный chat_id к профилю данных в .env и запустите assistant.bot --demo.')
    if not (config.dataset / 'inbox.csv').is_file():
        parser.error('Укажите каталог с inbox.csv в ASSISTANT_DATASET.')
    data = DemoData(config.dataset, CUSTOMER_DEMO_DAY)
    if data.is_synthetic:
        print('Данные демо: синтетический пример из demo_dataset/.', flush=True)
    if not args.web:
        try:
            run_day(new_run(config), manual=args.manual)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        return

    import uvicorn

    from .web import HOST, PORT, create_app

    web_token = config.env().get('WEB_TOKEN')
    local_token = None
    if not web_token:
        if not data.is_synthetic:
            parser.error('Задайте WEB_TOKEN в .env.')
        local_token = web_token = token_urlsafe(24)
    settings = new_run(config)
    replay_day = CUSTOMER_DEMO_DAY if not args.manual and data.is_snapshot else None

    def replay() -> None:
        try:
            run_day(settings, manual=args.manual, replay_day=replay_day)
        except (ValueError, OSError) as exc:
            print(f'Демо прервано. {exc}', flush=True)

    @asynccontextmanager
    async def demo_lifespan(_app):
        print(f'Стенд: http://{HOST}:{PORT} · после сценария выход по Ctrl+C.', flush=True)
        if local_token:
            print(f'Токен этого запуска: {local_token}', flush=True)
        Thread(target=replay, daemon=True).start()
        yield

    uvicorn.run(create_app(settings, lifespan=demo_lifespan, replay_day=replay_day, web_token=web_token),
                host=HOST, port=PORT)


if __name__ == '__main__':
    main()
