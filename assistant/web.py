from __future__ import annotations

import argparse
import hashlib
import hmac
from datetime import date
from pathlib import Path
from posixpath import normpath
from typing import Annotated
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfoNotFoundError

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi import Path as RoutePath
from fastapi.responses import HTMLResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData

from .metrics import ru_number
from .morning import _quantity
from .profile import DEFAULT_ROUTES, TimeAssumptions, WEEKDAYS
from .profile_store import Profiles
from .recording_web import recorder_routes
from .service import Service
from .settings import Settings
from .web_results import Results

HOST, PORT = '127.0.0.1', 18081
COOKIES = 'assistant_session'
ResultId = Annotated[int, RoutePath(ge=1, le=2**63 - 1)]
DAYS = dict(zip(WEEKDAYS, ('Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс'), strict=True))
ASSUMPTION_LABELS = {
    'minutes_per_email': 'Минут на письмо',
    'minutes_per_meeting': 'Минут на встречу',
    'minutes_per_protocol': 'Минут на подготовку протокола',
    'delegated_meetings_per_week': 'Делегированных встреч в неделю',
    'minutes_per_plan': 'Минут на план дня',
    'minutes_per_reminder': 'Минут на напоминание',
    'employee_hour_rub': 'Ставка сотрудника, ₽/ч',
}
TEMPLATES = Environment(
    loader=FileSystemLoader(Path(__file__).with_name('templates')),
    autoescape=select_autoescape(['html']),
)
TEMPLATES.filters['quantity'] = _quantity
TEMPLATES.filters['ru_number'] = ru_number


def weekly_projection(workbook: Path) -> tuple[str, str] | None:
    """Read the two cached scenario results from the submission workbook."""
    spreadsheet = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    document_rels = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    package_rels = 'http://schemas.openxmlformats.org/package/2006/relationships'
    try:
        with ZipFile(workbook) as archive:
            book = ElementTree.fromstring(archive.read('xl/workbook.xml'))
            sheet = book.find(f'.//{{{spreadsheet}}}sheet[@name="Неделя"]')
            if sheet is None:
                return None
            relationship_id = sheet.attrib[f'{{{document_rels}}}id']
            relations = ElementTree.fromstring(archive.read('xl/_rels/workbook.xml.rels'))
            relation = relations.find(f'{{{package_rels}}}Relationship[@Id="{relationship_id}"]')
            if relation is None:
                return None
            target = relation.attrib['Target']
            path = target.lstrip('/') if target.startswith('/') else normpath(f'xl/{target}')
            cells = ElementTree.fromstring(archive.read(path))
            low, high = (float(cells.findtext(f'.//{{{spreadsheet}}}c[@r="{cell}"]/{{{spreadsheet}}}v') or '')
                         for cell in ('B26', 'C26'))
            return ru_number(low, '.2f'), ru_number(high, '.2f')
    except (OSError, BadZipFile, KeyError, ValueError, ElementTree.ParseError):
        return None


def form_values(data: dict) -> dict:
    return {
        **data, 'protected_slots': [*data.get('protected_slots', []), {}],
        'operations_assignee': (data['operations_assignee'] if data.get('operations_assignee') is not None
                                else data.get('routes', DEFAULT_ROUTES).get('access', '')),
        'authority': data.get('authority', {}),
        'rhythm': {'morning': '08:30', 'weekly': 'Пятница, 17:00', **data.get('rhythm', {})},
        'time_assumptions': {**vars(TimeAssumptions()), **data.get('time_assumptions', {})},
    }


def apply_form(data: dict, form: FormData, *, create: bool) -> dict:
    def value(name: str) -> str:
        return str(form.get(name, '')).strip()

    data.update(name=value('name'), timezone=value('timezone'), style=value('style'))
    if 'operations_assignee' in form:
        data['operations_assignee'] = value('operations_assignee')
    if create:
        data['id'] = value('id')
    if not data['timezone']:
        raise ValueError('Укажите часовой пояс, например Europe/Moscow.')
    for key in ('goals', 'vip_senders', 'always_ask'):
        data[key] = [line.strip() for line in value(key).splitlines() if line.strip()]
    data.setdefault('authority', {})['expense_limit_rub'] = int(value('expense_limit_rub'))
    data['reminder_days'] = int(value('reminder_days'))
    data.setdefault('time_assumptions', {}).update({key: int(value(key)) for key in ASSUMPTION_LABELS if key in form})
    rhythm = data.setdefault('rhythm', {})
    for key in ('morning', 'weekly'):
        if key in form:
            rhythm[key] = value(key)
    if 'telegram_chat' in form:
        data['telegram_chat'] = int(value('telegram_chat')) if value('telegram_chat') else None
    protection = data.setdefault('calendar_protection', {})
    for key in ('strategy_minutes', 'one_on_one_minutes', 'briefing_before_minutes'):
        if key in form:
            protection[key] = int(value(key))
    if 'employees' in form:
        protection['employees'] = [line.strip() for line in value('employees').splitlines() if line.strip()]
    slots = []
    for index in range(len(data.get('protected_slots', [])) + 1):
        if value(f'delete_{index}'):
            continue
        slot = {key: value(f'{key}_{index}') for key in ('title', 'start', 'end')}
        weekdays = form.getlist(f'weekdays_{index}')
        if any(slot.values()) or weekdays:
            slots.append({**slot, 'weekdays': weekdays})
    data['protected_slots'] = slots
    return data


def create_app(settings: Settings | None = None, *, lifespan=None, replay_day: date | None = None,
               web_token: str | None = None) -> FastAPI:
    settings = (settings or Settings.load()).active()
    replay_day = replay_day or settings.replay_day()
    config = settings.env()
    token = web_token or config.get('WEB_TOKEN') or ''
    if not token:
        raise ValueError('Задайте WEB_TOKEN в .env.')
    secure = config.get('WEB_COOKIE_SECURE') == '1'
    session = hmac.new(token.encode(), b'assistant-web-session', hashlib.sha256).hexdigest()
    csrf = hmac.new(token.encode(), b'assistant-web-csrf', hashlib.sha256).hexdigest()
    profiles = Profiles(settings)
    projection = weekly_projection(Path(__file__).resolve().parents[1] / 'calculation.xlsx') if replay_day else None
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.middleware('http')
    async def headers(request: Request, call_next):
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Content-Security-Policy'] = "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        return response

    def authenticated(request: Request) -> bool:
        cookie = request.cookies.get(COOKIES, '').encode()
        authorization = request.headers.get('Authorization', '').encode()
        return hmac.compare_digest(cookie, session.encode()) or hmac.compare_digest(
            authorization, b'Bearer ' + token.encode())

    def render(template: str, *, status_code: int = 200, **values) -> HTMLResponse:
        return HTMLResponse(TEMPLATES.get_template(template).render(
            csrf=csrf, days=DAYS, assumption_labels=ASSUMPTION_LABELS, demo=settings.demo, **values),
            status_code=status_code)

    def profile_list() -> list:
        return [profiles.get(profile_id) for profile_id in profiles.paths()]

    def overview(profile_id: str | None) -> dict:
        all_profiles = profile_list()
        selected = profile_id or (all_profiles[0].id if all_profiles else None)
        if selected not in {profile.id for profile in all_profiles}:
            raise HTTPException(404, 'Профиль не найден')
        customer_day = replay_day if selected == settings.dataset_profile else None
        service = Service(settings, selected, demo_day=customer_day)
        # Read the counts after the feed so they include every import shown there.
        events = service.events()
        metrics = service.metrics()
        empty_profile = (selected != settings.dataset_profile and not any(service.dataset.glob('*'))
                         and not events and not metrics['open_before'] and not metrics['mail_total']
                         and not metrics['protocols'] and not metrics['tasks']['tasks'])
        results = Results(settings, selected, customer_day)
        return dict(profiles=all_profiles, profile=service.profile,
                    metrics=metrics, events=events, empty_profile=empty_profile,
                    event_links=results.event_links(), plan_day=customer_day if results.plan() else None,
                    customer_week=customer_day is not None, projection=projection if customer_day else None)

    def signed_in() -> RedirectResponse:
        response = RedirectResponse('/', status_code=303)
        # lax: вход по ссылке из мессенджера — переход с другого сайта, strict-кука не дошла бы до '/'
        response.set_cookie(COOKIES, session, httponly=True, secure=secure, samesite='lax', max_age=8 * 3600)
        return response

    @app.get('/login', response_class=HTMLResponse)
    def login_form(token_param: str = Query('', alias='token')):
        if token_param:
            if hmac.compare_digest(token_param.encode(), token.encode()):
                return signed_in()
            return render('login.html', status_code=401, error='Неверный токен.')
        return render('login.html')

    @app.post('/login', response_class=HTMLResponse)
    async def login(request: Request):
        async with request.form() as form:
            password = str(form.get('token', ''))
        if not hmac.compare_digest(password.encode(), token.encode()):
            return render('login.html', status_code=401, error='Неверный токен.')
        return signed_in()

    @app.get('/', response_class=HTMLResponse)
    def index(request: Request, profile: str | None = None):
        if not authenticated(request):
            return RedirectResponse('/login', status_code=303)
        return render('index.html', **overview(profile))

    @app.get('/dashboard', response_class=HTMLResponse)
    def dashboard(request: Request, profile: str):
        if not authenticated(request):
            raise HTTPException(401)
        return render('dashboard.html', **overview(profile))

    def result_page(request: Request, profile_id: str, view: str, item: int | None = None) -> HTMLResponse:
        if not authenticated(request):
            raise HTTPException(401)
        try:
            profile = profiles.get(profile_id)
        except ValueError as exc:
            raise HTTPException(404, 'Профиль не найден') from exc
        results = Results(settings, profile.id, replay_day)
        if view == 'protocol':
            data = results.protocol(item)
        elif view == 'correction':
            data = results.correction(item)
        else:
            plan = results.plan()
            data = dict(plan=plan, plan_day=results.replay_day) if plan else None
        if data is None:
            raise HTTPException(404, 'Результат не найден')
        return render('result.html', profile=profile, view=view, **data)

    @app.get('/results/{profile}/protocols/{item}', response_class=HTMLResponse)
    def protocol_result(request: Request, profile: str, item: ResultId):
        return result_page(request, profile, 'protocol', item)

    @app.get('/results/{profile}/corrections/{item}', response_class=HTMLResponse)
    def correction_result(request: Request, profile: str, item: ResultId):
        return result_page(request, profile, 'correction', item)

    @app.get('/results/{profile}/plan', response_class=HTMLResponse)
    def plan_result(request: Request, profile: str):
        return result_page(request, profile, 'plan')

    def editor(data: dict, *, create: bool, status_code: int = 200, error: str = '') -> HTMLResponse:
        return render('profile.html', status_code=status_code, data=form_values(data), create=create, error=error,
                      current_id=data.get('id', ''), dataset_profile=settings.dataset_profile)

    def editor_data(profile_id: str | None) -> dict:
        try:
            return profiles.template() if profile_id is None else profiles.data(profile_id)
        except ValueError as exc:
            raise HTTPException(404, 'Профиль не найден') from exc

    @app.get('/profiles/new', response_class=HTMLResponse)
    @app.get('/profiles/{profile_id}/edit', response_class=HTMLResponse)
    def edit_page(request: Request, profile_id: str | None = None):
        if not authenticated(request):
            return RedirectResponse('/login', status_code=303)
        return editor(editor_data(profile_id), create=profile_id is None)

    def persist(profile_id: str | None, form: FormData):
        data = editor_data(profile_id)
        create = profile_id is None
        try:
            profile = profiles.save(apply_form(data, form, create=create), create=create)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            message = 'Укажите корректный часовой пояс IANA.' if isinstance(exc, ZoneInfoNotFoundError) else str(exc)
            return editor(data, create=create, status_code=422, error=message)
        return RedirectResponse(f'/?profile={profile.id}', status_code=303)

    @app.post('/profiles/new', response_class=HTMLResponse)
    @app.post('/profiles/{profile_id}/edit', response_class=HTMLResponse)
    async def save_profile(request: Request, profile_id: str | None = None):
        if not authenticated(request):
            raise HTTPException(401)
        async with request.form() as form:
            if not hmac.compare_digest(str(form.get('csrf', '')).encode(), csrf.encode()):
                raise HTTPException(403)
            return await run_in_threadpool(persist, profile_id, form)

    app.include_router(recorder_routes(settings, profiles, authenticated, csrf, render))
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description='Локальный веб-стенд')
    parser.add_argument('--demo', action='store_true')
    args = parser.parse_args()
    try:
        app = create_app(Settings.load(demo=args.demo))
    except ValueError as exc:
        parser.error(str(exc))
    uvicorn.run(app, host=HOST, port=PORT)


if __name__ == '__main__':
    main()
