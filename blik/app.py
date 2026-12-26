"""Сервер: приём заметок с телефона и экраны."""
import asyncio
import json
import logging
import time as clock
from contextlib import asynccontextmanager
from datetime import date as Day, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Form, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, selectinload, sessionmaker
from starlette.datastructures import UploadFile
from starlette.middleware.sessions import SessionMiddleware

from . import service
from .config import Settings
from .db import Card, CardState, Note, NoteState, now
from .deliver import Refused, TryLater
from .parse import CardType
from .phrases import NAMES, say
from .ru import human_date, human_moment, plural
from .service import AUDIO_TYPES, Current, Problem

HERE = Path(__file__).parent
MAX_AUDIO = 50 * 1024 * 1024
WAIT_SECONDS = 20
BUSY = (NoteState.RECEIVED, NoteState.TRANSCRIBED)
logger = logging.getLogger("blik.app")


class NeedLogin(Exception):
    pass


class CardPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: CardType | None = None
    title: str | None = None
    person: str | None = None
    date: Day | None = None
    time: str | None = Field(None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    duration_min: int | None = Field(None, ge=5, le=1440)


def card_json(card: Card) -> dict[str, Any]:
    return {
        "id": card.id, "type": card.type, "title": card.title, "person": card.person,
        "date": card.date.isoformat() if card.date else None, "time": card.time, "duration_min": card.duration_min,
        "quote": card.quote, "unsure": card.unsure, "state": card.state, "error": card.error or None,
        "url": card.external_url,
    }


def note_json(note: Note, llm_down: bool = False) -> dict[str, Any]:
    return {
        "id": note.id, "state": note.state, "say": say(note, llm_down), "text": note.text,
        "recorded_at": note.recorded_at.isoformat(), "cards": [card_json(c) for c in note.cards],
    }


def create_app(settings: Settings, sessions: sessionmaker, probes: dict[str, Any] | None = None, tasks=None,
               background=None) -> FastAPI:
    """probes: имя части и функция «жива ли она»; background запускается вместе с сервером."""
    probes = probes or {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        with sessions.begin() as db:
            service.sync_users(db, settings)
        if background:
            background.start()
        yield
        if background:
            background.stop.set()

    app = FastAPI(title="Блик", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(
        SessionMiddleware, secret_key=settings.app.secret, session_cookie="blik", same_site="lax",
        https_only=settings.app.https, max_age=180 * 24 * 3600,
    )
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    pages = Jinja2Templates(directory=HERE / "templates")
    pages.env.globals.update(
        kind_names={kind: forms[0].capitalize() for kind, forms in NAMES.items()}, human_date=human_date, plural=plural,
        demo_parts=settings.demo_parts, CardState=CardState, NoteState=NoteState, can_reparse=service.can_reparse,
    )

    @app.middleware("http")
    async def protect(request: Request, call_next):
        # Формы принимаем только со своих страниц
        origin = request.headers.get("origin")
        if request.method not in ("GET", "HEAD") and origin and "authorization" not in request.headers:
            if urlsplit(origin).netloc != request.headers.get("host"):
                return JSONResponse({"error": "Чужая страница"}, 403)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        if not request.url.path.startswith("/static"):
            response.headers["Cache-Control"] = "no-store"
        return response

    # --- Кто пришёл ---

    def database():
        with sessions.begin() as db:
            yield db

    # scope="function": запись завершается до ответа, иначе следующая страница увидит старые данные
    Db = Annotated[Session, Depends(database, scope="function")]

    def phone_user(request: Request, db: Db) -> Current:
        kind, _, raw = request.headers.get("authorization", "").partition(" ")
        found = service.by_key(db, settings, raw.strip()) if kind.lower() == "bearer" and raw.strip() else None
        if found is None:
            raise Problem("Ключ не подходит", 401)
        return found[0]

    def web_user(request: Request, db: Db) -> Current:
        key_id = request.session.get("key")
        user = service.by_key_id(db, settings, key_id) if key_id else None
        if user is None:
            raise NeedLogin
        return user

    Phone = Annotated[Current, Depends(phone_user)]
    Web = Annotated[Current, Depends(web_user)]

    def wants_json(request: Request) -> bool:
        return request.url.path.startswith("/api") or request.url.path == "/health"

    @app.exception_handler(NeedLogin)
    async def to_login(request: Request, error: NeedLogin):
        return RedirectResponse("/login", 303)

    @app.exception_handler(Problem)
    async def show_problem(request: Request, error: Problem):
        if wants_json(request):
            return JSONResponse({"error": str(error)}, error.status)
        return pages.TemplateResponse(request, "problem.html", {"text": str(error)}, status_code=error.status)

    @app.exception_handler(OperationalError)
    async def database_down(request: Request, error: OperationalError):
        # Не 200: телефон оставит запись в своей очереди и отправит её позже
        logger.error("база недоступна: %s", type(error.orig).__name__)
        return await show_problem(request, Problem("База недоступна, попробуйте через минуту", 503))

    def llm_down(db: Session) -> bool:
        return service.flag(db, "llm", timedelta(minutes=2)) == "down"

    # --- Телефон ---

    async def read_limited(request: Request) -> bytes:
        body = bytearray()
        async for part in request.stream():
            body += part
            if len(body) > MAX_AUDIO:
                raise Problem("Запись больше 50 МБ", 413)
        return bytes(body)

    @app.post("/api/notes")
    async def post_note(request: Request, user: Phone):
        """Принимает запись как файл формы, как тело запроса или готовый текст."""
        if int(request.headers.get("content-length") or 0) > MAX_AUDIO + 100_000:
            raise Problem("Запись больше 50 МБ", 413)
        kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
        audio, said, name = None, "", ""
        recorded = request.query_params.get("recorded_at", "")
        if kind in ("multipart/form-data", "application/x-www-form-urlencoded"):
            form = await request.form(max_part_size=MAX_AUDIO)
            upload = form.get("file")
            if isinstance(upload, UploadFile):
                audio, name = await upload.read(), upload.filename or ""
            said = str(form.get("text") or "")
            recorded = str(form.get("recorded_at") or recorded)
        elif kind == "application/json":
            try:
                data = json.loads(await read_limited(request))
                said, recorded = str(data.get("text") or ""), str(data.get("recorded_at") or recorded)
            except (ValueError, AttributeError) as error:
                raise Problem("Непонятный запрос", 400) from error
        else:
            audio, name = await read_limited(request), request.query_params.get("name", "")
        if audio is not None and len(audio) > MAX_AUDIO:
            raise Problem("Запись больше 50 МБ", 413)
        moment = next(filter(None, (service.parse_recorded(v, user.zone) for v in (recorded, name) if v)), None) or now()

        def save() -> tuple[int, bool]:
            with sessions.begin() as db:
                note, repeated = service.add_note(db, settings, user, moment, audio, Path(name).suffix or ".m4a", said)
                return note.id, repeated

        def read(note_id: int) -> tuple[dict, bool]:
            with sessions() as db:
                note = service.get_note(db, user, note_id)
                down = llm_down(db)
                done = note.state not in BUSY or (note.state == NoteState.TRANSCRIBED and down)
                return note_json(note, down), done

        # Сначала сохраняем, потом ждём: если связь оборвётся, заметка уже на сервере
        note_id, repeated = await run_in_threadpool(save)
        deadline = clock.monotonic() + WAIT_SECONDS
        while True:
            answer, done = await run_in_threadpool(read, note_id)
            if done or clock.monotonic() > deadline:
                return {**answer, "repeated": repeated}
            await asyncio.sleep(0.5)

    @app.get("/api/notes/{note_id}")
    def read_note(note_id: int, user: Phone, db: Db):
        return note_json(service.get_note(db, user, note_id), llm_down(db))

    @app.patch("/api/cards/{card_id}")
    def patch_card(card_id: int, patch: CardPatch, user: Phone, db: Db):
        card = service.get_card(db, user, card_id)
        fields = {name: getattr(card, name) for name in CardPatch.model_fields}
        fields.update(patch.model_dump(exclude_unset=True))
        return card_json(service.edit_card(db, user, card_id, **fields))

    @app.post("/api/cards/{card_id}/confirm")
    def api_confirm(card_id: int, user: Phone, db: Db):
        return card_json(service.confirm_card(db, user, card_id))

    @app.post("/api/cards/{card_id}/reject")
    def api_reject(card_id: int, user: Phone, db: Db):
        return card_json(service.reject_card(db, user, card_id))

    health_cache: dict[str, Any] = {"at": 0.0, "parts": {}}

    @app.get("/health")
    def health(db: Db):
        db.execute(text("SELECT 1"))
        if clock.monotonic() - health_cache["at"] > 60 or not health_cache["at"]:
            health_cache.update(at=clock.monotonic(), parts={name: bool(probe()) for name, probe in probes.items()})
        parts = {"db": True, "worker": service.flag(db, "worker", timedelta(minutes=2)) == "up", **health_cache["parts"]}
        return {"ok": all(parts.values()), "parts": parts, "demo": bool(settings.demo_parts)}

    # --- Экраны ---

    def page(request: Request, name: str, user: Current, **data):
        local = datetime.now(user.zone)
        return pages.TemplateResponse(request, name, {
            "user": user, "today": local.date(),
            "moment": lambda value: human_moment(value.astimezone(user.zone), local), **data,
        })

    def back(request: Request, default: str = "/") -> RedirectResponse:
        """Возвращает на страницу, с которой нажали кнопку."""
        came = urlsplit(request.headers.get("referer", ""))
        same = came.netloc == request.headers.get("host") and came.path.startswith("/") and not came.path.startswith("//")
        return RedirectResponse(came.path if same and "/cards/" not in came.path else default, 303)

    @app.get("/login")
    def login_page(request: Request):
        return pages.TemplateResponse(request, "login.html", {"error": ""})

    @app.post("/login")
    def login(request: Request, db: Db, key: Annotated[str, Form()] = ""):
        found = service.by_key(db, settings, key.strip())
        if found is None:
            return pages.TemplateResponse(request, "login.html", {"error": "Ключ не подходит"}, status_code=401)
        request.session.clear()
        request.session["key"] = found[1]
        return RedirectResponse("/", 303)

    @app.post("/logout")
    def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login", 303)

    def hints(db: Session, user: Current, cards: list[Card]) -> dict[int, str]:
        """Пояснения к задачам, которые достанутся не тому, кого назвали."""
        people = service.known(service.people_of(db, user.id))
        found = {}
        for card in cards:
            if card.type == "task" and card.state in (CardState.WAITING, CardState.ERROR):
                _, reason = service.responsible(card.person, people, user.settings.bitrix_id)
                if reason:
                    found[card.id] = reason
        return found

    @app.get("/")
    def today_page(request: Request, user: Web, db: Db):
        mine = select(Card).where(Card.user_id == user.id).options(selectinload(Card.note))
        order = (Note.recorded_at.desc(), Card.id)
        waiting = list(db.scalars(mine.join(Note).where(Card.state.in_([CardState.WAITING, CardState.ERROR, CardState.SENDING])).order_by(*order)))
        done = list(db.scalars(
            mine.join(Note).where(Card.state == CardState.DONE, Note.created_at > now() - timedelta(days=1)).order_by(*order).limit(20)
        ))
        busy = list(db.scalars(select(Note).where(Note.user_id == user.id, Note.state.in_(BUSY)).order_by(Note.recorded_at.desc())))
        failed = list(db.scalars(select(Note).where(
            Note.user_id == user.id, Note.state.in_([NoteState.FAILED, NoteState.SILENT]), Note.created_at > now() - timedelta(days=1),
        )))
        return page(request, "today.html", user, waiting=waiting, done=done, busy=busy, failed=failed,
                    hints=hints(db, user, waiting), llm_down=llm_down(db),
                    refresh=bool(busy) or any(c.state == CardState.SENDING for c in waiting))

    @app.post("/notes")
    def write_note(user: Web, db: Db, text: Annotated[str, Form()] = ""):
        service.add_note(db, settings, user, now(), text=text[:20_000])
        return RedirectResponse("/", 303)

    @app.get("/notes")
    def notes_page(request: Request, user: Web, db: Db):
        notes = list(db.scalars(
            select(Note).where(Note.user_id == user.id).options(selectinload(Note.cards)).order_by(Note.recorded_at.desc()).limit(200)
        ))
        return page(request, "notes.html", user, notes=notes)

    @app.get("/notes/{note_id}")
    def note_page(request: Request, note_id: int, user: Web, db: Db):
        note = service.get_note(db, user, note_id)
        refresh = note.state in BUSY or any(c.state == CardState.SENDING for c in note.cards)
        return page(request, "note.html", user, note=note, hints=hints(db, user, note.cards), llm_down=llm_down(db), refresh=refresh)

    @app.get("/notes/{note_id}/audio")
    def note_audio(note_id: int, user: Web, db: Db):
        note = service.get_note(db, user, note_id)
        path = settings.app.data_dir / note.audio_path if note.audio_path else None
        if path is None or not path.is_file():
            raise service.NotFound
        return FileResponse(path, media_type=AUDIO_TYPES.get(path.suffix, "application/octet-stream"))

    @app.post("/notes/{note_id}/text")
    def save_text(note_id: int, user: Web, db: Db, text: Annotated[str, Form()] = ""):
        service.edit_text(db, user, note_id, text[:20_000])
        return RedirectResponse(f"/notes/{note_id}", 303)

    @app.post("/notes/{note_id}/retry")
    def retry(note_id: int, user: Web, db: Db):
        service.retry_note(db, user, note_id)
        return RedirectResponse(f"/notes/{note_id}", 303)

    @app.post("/notes/{note_id}/delete")
    def remove_note(note_id: int, user: Web, db: Db):
        service.delete_note(db, settings, user, note_id)
        return RedirectResponse("/notes", 303)

    @app.get("/cards/{card_id}")
    def card_page(request: Request, card_id: int, user: Web, db: Db):
        card = service.get_card(db, user, card_id)
        if card.state not in (CardState.WAITING, CardState.ERROR):
            return RedirectResponse(f"/notes/{card.note_id}", 303)
        return page(request, "card.html", user, card=card, people=service.people_of(db, user.id), error="")

    @app.post("/cards/{card_id}")
    def save_card(
        request: Request, card_id: int, user: Web, db: Db, type: Annotated[str, Form()], title: Annotated[str, Form()],
        person: Annotated[str, Form()] = "", date: Annotated[str, Form()] = "", time: Annotated[str, Form()] = "",
        duration_min: Annotated[str, Form()] = "", action: Annotated[str, Form()] = "save",
    ):
        try:
            patch = CardPatch(type=type, date=date or None, time=time[:5] or None, duration_min=duration_min or None)
        except ValueError as error:
            raise Problem("Проверьте дату, время и длительность", 422) from error
        service.edit_card(db, user, card_id, type=type, title=title, person=person, date=patch.date, time=patch.time,
                          duration_min=patch.duration_min)
        if action == "confirm":
            service.confirm_card(db, user, card_id)
        return RedirectResponse("/", 303)

    @app.post("/cards/{card_id}/confirm")
    def confirm(request: Request, card_id: int, user: Web, db: Db):
        card = service.get_card(db, user, card_id)
        if card.type == "meeting" and not (card.date and card.time):
            return RedirectResponse(f"/cards/{card_id}", 303)
        service.confirm_card(db, user, card_id)
        return back(request)

    @app.post("/cards/{card_id}/reject")
    def reject(request: Request, card_id: int, user: Web, db: Db):
        service.reject_card(db, user, card_id)
        return back(request)

    @app.post("/cards/{card_id}/restore")
    def restore(request: Request, card_id: int, user: Web, db: Db):
        service.restore_card(db, user, card_id)
        return back(request)

    staff_cache: dict[str, Any] = {"at": 0.0, "rows": [], "error": ""}

    def staff() -> tuple[list[tuple[int, str]], str]:
        """Сотрудники Битрикса для выбора. Спрашиваем не чаще раза в пять минут."""
        if tasks and (not staff_cache["at"] or clock.monotonic() - staff_cache["at"] > 300):
            try:
                staff_cache.update(rows=tasks.employees(), error="")
            except (TryLater, Refused) as error:
                staff_cache.update(rows=[], error=str(error))
            staff_cache["at"] = clock.monotonic()
        return staff_cache["rows"], staff_cache["error"]

    @app.get("/people")
    def people_page(request: Request, user: Web, db: Db):
        rows, error = staff()
        since = now() - timedelta(days=14)
        return page(request, "people.html", user, people=service.people_of(db, user.id), staff=rows, staff_error=error,
                    names=dict(rows), stats=service.stats(db, user.id, since), keep_days=settings.app.keep_audio_days)

    @app.post("/people")
    def save_person(
        user: Web, db: Db, name: Annotated[str, Form()] = "", aliases: Annotated[str, Form()] = "",
        bitrix_id: Annotated[str, Form()] = "", person_id: Annotated[str, Form()] = "",
    ):
        if (bitrix_id and not bitrix_id.isdecimal()) or (person_id and not person_id.isdecimal()):
            raise Problem("Номер сотрудника состоит только из цифр", 422)
        service.save_person(db, user, int(person_id) if person_id else None, name, aliases, int(bitrix_id) if bitrix_id else None)
        return RedirectResponse("/people", 303)

    @app.post("/people/{person_id}/delete")
    def remove_person(person_id: int, user: Web, db: Db):
        service.delete_person(db, user, person_id)
        return RedirectResponse("/people", 303)

    @app.get("/manifest.webmanifest")
    def manifest():
        return Response(json.dumps({
            "name": "Блик", "short_name": "Блик", "lang": "ru", "start_url": "/", "display": "standalone",
            "background_color": "#fbfbf9", "theme_color": "#fbfbf9",
            "icons": [{"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"}],
        }, ensure_ascii=False), media_type="application/manifest+json")

    return app
