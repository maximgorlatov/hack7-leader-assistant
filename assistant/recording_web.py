from __future__ import annotations

import hmac
from datetime import datetime
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from .profile_store import Profiles
from .recordings import MAX_BYTES, PART_BYTES, RecordingError, Recordings
from .service import Service
from .settings import Settings

ASSET = Path(__file__).with_name('static') / 'record.js'


class Start(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    extension: str = Field(max_length=5)
    provider: str = Field(max_length=12)
    recipients: list[str] = Field(default_factory=list, max_length=100)


class Finish(BaseModel):
    count: int
    ended_at: datetime


class Approval(BaseModel):
    revision: int


def recorder_routes(settings: Settings, profiles: Profiles, authenticated, csrf: str, render) -> APIRouter:
    router = APIRouter()

    def recordings(profile: str) -> Recordings:
        try:
            return Recordings(Service(settings, profile))
        except ValueError as exc:
            raise HTTPException(404, 'Профиль не найден.') from exc

    def authorized(request: Request) -> None:
        if not authenticated(request):
            raise HTTPException(401, 'Войдите на стенд.')

    def writable(request: Request, _: None = Depends(authorized)) -> None:
        if not hmac.compare_digest(request.headers.get('X-CSRF-Token', '').encode(), csrf.encode()):
            raise HTTPException(403, 'Обновите страницу и повторите запрос.')

    def apply(action, *args):
        try:
            return action(*args)
        except RecordingError as exc:
            raise HTTPException(exc.status, str(exc)) from exc

    @router.get('/record')
    def record_page(request: Request, profile: str | None = None):
        if not authenticated(request):
            return RedirectResponse('/login', status_code=303)
        accounts = profiles.paths()
        selected = profile or (settings.dataset_profile if settings.dataset_profile in accounts else next(iter(accounts), ''))
        store = recordings(selected)
        config = settings.env()
        return render('record.html', profile=store.service.profile, accounts=[profiles.get(key) for key in accounts],
                      speechkit=bool(config.get('SPEECHKIT_API_KEY')), deepgram=bool(config.get('DEEPGRAM_API_KEY')),
                      part_bytes=PART_BYTES, max_bytes=MAX_BYTES)

    @router.get('/record/assets/record.js')
    def script():
        return FileResponse(ASSET, media_type='text/javascript')

    @router.get('/record/{profile}/tasks')
    def tasks(request: Request, profile: str):
        if not authenticated(request):
            return RedirectResponse('/login', status_code=303)
        service = recordings(profile).service
        today = service.today()
        with service.registry() as registry:
            return render('record_tasks.html', profile=service.profile, pending=registry.pending(),
                          assignments=registry.assignments(today), today=today)

    @router.get('/record/{profile}/meeting/{recording_id}')
    def detail(request: Request, profile: str, recording_id: UUID):
        if not authenticated(request):
            return RedirectResponse('/login', status_code=303)
        store = recordings(profile)
        folder = store.folder(recording_id)
        item = apply(store.read, folder)
        draft = store.service.recording_draft(folder.name) if item['status'] == 'ready' else None
        transcript = folder / 'meeting-transcript.txt'
        return render('record_detail.html', profile=store.service.profile, item=item, draft=draft,
                      audio=(folder / 'recording.wav').is_file(),
                      transcript=transcript.read_text(encoding='utf-8') if transcript.is_file() else '')

    @router.get('/record/{profile}/meeting/{recording_id}/audio', dependencies=[Depends(authorized)])
    def audio(profile: str, recording_id: UUID):
        store = recordings(profile)
        folder = store.folder(recording_id)
        apply(store.read, folder)
        path = folder / 'recording.wav'
        if not path.is_file():
            raise HTTPException(404, 'Аудио ещё не готово.')
        return FileResponse(path, media_type='audio/wav')

    api = '/record/api/{profile}'
    item_path = api + '/{recording_id}'
    writes = [Depends(writable)]

    @router.get(api, dependencies=[Depends(authorized)])
    def recent(profile: str):
        return recordings(profile).recent()

    @router.get(item_path, dependencies=[Depends(authorized)])
    def read(profile: str, recording_id: UUID):
        store = recordings(profile)
        return apply(store.read, store.folder(recording_id))

    @router.put(item_path, dependencies=writes)
    def start(profile: str, recording_id: UUID, data: Start):
        store = recordings(profile)
        return apply(store.start, recording_id, data.title, data.extension, data.provider, data.recipients)

    @router.put(item_path + '/parts/{index}', dependencies=writes)
    async def put(request: Request, profile: str, recording_id: UUID, index: int):
        chunk = bytearray()
        try:
            async for piece in request.stream():
                if len(chunk) + len(piece) > PART_BYTES:
                    raise HTTPException(413, 'Часть записи превышает допустимый размер.')
                chunk.extend(piece)
        except ClientDisconnect:
            raise HTTPException(400, 'Отправка части записи прервана.') from None
        store = await run_in_threadpool(recordings, profile)
        received = await run_in_threadpool(apply, store.put, store.folder(recording_id), index, bytes(chunk))
        return {'received': received}

    @router.post(item_path + '/finish', status_code=202, dependencies=writes)
    def finish(profile: str, recording_id: UUID, data: Finish, background: BackgroundTasks):
        store = recordings(profile)
        folder = store.folder(recording_id)
        state = apply(store.finish, folder, data.count, data.ended_at)
        if state['status'] in ('queued', 'processing'):
            background.add_task(store.process, folder)
        return {'status': state['status']}

    @router.post(item_path + '/retry', status_code=202, dependencies=writes)
    def retry(profile: str, recording_id: UUID, background: BackgroundTasks):
        store = recordings(profile)
        folder = store.folder(recording_id)
        state = apply(store.read, folder)
        if state['status'] not in ('queued', 'processing', 'error'):
            raise HTTPException(409, 'Повторный разбор сейчас недоступен.')
        background.add_task(store.process, folder)
        return {'status': state['status']}

    @router.delete(item_path, status_code=204, dependencies=writes)
    def delete(profile: str, recording_id: UUID):
        store = recordings(profile)
        apply(store.delete, store.folder(recording_id))

    @router.post(item_path + '/approve', dependencies=writes)
    def approve(profile: str, recording_id: UUID, data: Approval):
        store = recordings(profile)
        folder = store.folder(recording_id)
        item = apply(store.read, folder)
        draft = store.service.recording_draft(folder.name) if item['status'] == 'ready' else None
        if not draft:
            raise HTTPException(404, 'Протокол ещё не готов.')
        try:
            return {'message': store.service.approve_protocol(draft.id, data.revision)}
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    return router
