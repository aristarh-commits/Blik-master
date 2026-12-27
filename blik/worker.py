"""Обработчик: распознаёт, разбирает и отправляет.

Три независимых цикла, каждый в своём потоке. Состояние хранится в базе, поэтому
после перезапуска работа продолжается с того шага, на котором остановилась.
Обработчик должен быть один, за этим следит lock().
"""
import logging
import signal
import threading
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from .config import Settings
from .db import Card, CardState, Note, NoteState, User, now
from .deliver import Meetings, Outgoing, Refused, Tasks, TryLater
from .parse import Llm, LlmRejected, LlmUnavailable, parse, whole_note
from .service import known, log, people_of, purge_audio, responsible, set_flag
from .speech import BadAudio, Speech

logger = logging.getLogger("blik.worker")

LLM_PAUSE = timedelta(seconds=30)
SPEECH_TRIES = 3
PARSE_TRIES = 3
SEND_PAUSES = [timedelta(seconds=10), timedelta(seconds=60)]  # всего три попытки
LOCK_NUMBER = 0x426C696B


class Worker:
    def __init__(
        self, settings: Settings, sessions: sessionmaker, speech: Speech, llm: Llm, tasks: Tasks,
        meetings: dict[str, Meetings],
    ):
        self.settings, self.sessions = settings, sessions
        self.speech, self.llm, self.tasks, self.meetings = speech, llm, tasks, meetings
        self.stop = threading.Event()
        self._lock_connection = None

    # --- Распознавание ---

    def step_speech(self) -> bool:
        with self.sessions() as db:
            note = self._next_note(db, NoteState.RECEIVED)
            if note is None:
                return False
            note_id, path, attempts = note.id, self.settings.app.data_dir / note.audio_path, note.attempts
        try:
            heard, seconds = self.speech.transcribe(path)
            state = NoteState.TRANSCRIBED if heard.strip() else NoteState.SILENT
        except (BadAudio, FileNotFoundError) as error:
            logger.warning("заметка %s: запись не читается: %s", note_id, error)
            heard, seconds, state = "", None, NoteState.FAILED
        except Exception:
            logger.exception("заметка %s: сбой распознавания", note_id)
            heard, seconds = "", None
            state = NoteState.RECEIVED if attempts + 1 < SPEECH_TRIES else NoteState.FAILED
        with self.sessions.begin() as db:
            note = db.get(Note, note_id)
            if note is None or note.state != NoteState.RECEIVED:
                return True
            if state == NoteState.RECEIVED:
                note.attempts, note.try_at = attempts + 1, now() + LLM_PAUSE
            else:
                note.text, note.seconds, note.state = heard, seconds, state
                note.attempts, note.try_at = 0, now()
            log(db, f"speech_{state}", note.user_id, f"note:{note_id}")
        return True

    # --- Разбор ---

    def step_parse(self) -> bool:
        with self.sessions() as db:
            note = self._next_note(db, NoteState.TRANSCRIBED)
            if note is None:
                return False
            slug = db.get(User, note.user_id).slug
            note_id, said, attempts = note.id, note.text, note.attempts
            people = known(people_of(db, note.user_id))
            recorded = note.recorded_at
        user = self.settings.users.get(slug)
        if user is None:
            logger.error("в настройках больше нет пользователя %s, его заметки ждут", slug)
            with self.sessions.begin() as db:
                db.get(Note, note_id).try_at = now() + timedelta(hours=1)
            return True
        try:
            drafts = parse(said, recorded.astimezone(ZoneInfo(user.timezone)), people, self.llm)
        except LlmUnavailable as error:
            logger.info("модель недоступна: %s", error)
            with self.sessions.begin() as db:
                set_flag(db, "llm", "down")
                if note := db.get(Note, note_id):
                    note.try_at = now() + LLM_PAUSE
            return False
        except LlmRejected as error:
            logger.warning("заметка %s: модель не справилась: %s", note_id, error)
            if attempts + 1 < PARSE_TRIES:
                with self.sessions.begin() as db:
                    if note := db.get(Note, note_id):
                        note.attempts, note.try_at = attempts + 1, now() + LLM_PAUSE
                return True
            drafts = [whole_note(said)]
        with self.sessions.begin() as db:
            set_flag(db, "llm", "up")
            note = db.get(Note, note_id)
            # Пока модель думала, человек мог исправить текст или удалить заметку
            if note is None or note.state != NoteState.TRANSCRIBED or note.text != said:
                return True
            note.cards = [Card(user_id=note.user_id, **draft.model_dump()) for draft in drafts]
            note.state, note.attempts = NoteState.PARSED, 0
            log(db, "note_parsed", note.user_id, f"note:{note_id}")
        return True

    # --- Отправка ---

    def step_send(self) -> bool:
        with self.sessions.begin() as db:
            card = db.scalar(
                select(Card).where(Card.state == CardState.SENDING, Card.try_at <= now()).order_by(Card.try_at, Card.id).limit(1)
            )
            if card is None:
                return False
            slug = db.get(User, card.user_id).slug
            user = self.settings.users.get(slug)
            earlier = card.first_attempt_at
            # Попытку записываем до обращения наружу: если сервер упадёт посреди
            # отправки, следующая попытка сначала поищет уже созданную задачу
            card.attempts += 1
            card.first_attempt_at = earlier or now()
            card_id, attempts, kind = card.id, card.attempts, card.type
            outgoing = None
            if user:
                who, _ = responsible(card.person, known(people_of(db, card.user_id)), user.bitrix_id)
                outgoing = Outgoing(
                    uid=card.uid, title=card.title, quote=card.quote, person=card.person, date=card.date,
                    time=card.time, duration_min=card.duration_min, timezone=user.timezone,
                    responsible_id=who, first_attempt_at=earlier,
                )
        try:
            if outgoing is None:
                raise Refused("Пользователя больше нет в настройках")
            target = self.tasks if kind == "task" else self.meetings[slug]
            delivered, failure, again = target.send(outgoing), "", False
        except TryLater as error:
            delivered, failure, again = None, str(error), attempts <= len(SEND_PAUSES)
        except Refused as error:
            delivered, failure, again = None, str(error), False
        except Exception as error:
            logger.exception("карточка %s: непредвиденный сбой отправки", card_id)
            delivered, failure, again = None, f"Непредвиденная ошибка: {type(error).__name__}", False
        with self.sessions.begin() as db:
            card = db.get(Card, card_id)
            if delivered:
                card.state, card.error = CardState.DONE, ""
                card.external_id, card.external_url = delivered.external_id, delivered.url
                log(db, f"{kind}_sent", card.user_id, f"card:{card_id}")
            elif again:
                card.error, card.try_at = failure, now() + SEND_PAUSES[attempts - 1]
            else:
                card.state, card.error = CardState.ERROR, failure
                log(db, f"{kind}_failed", card.user_id, f"card:{card_id}")
        return True

    # --- Общее ---

    def _next_note(self, db: Session, state: NoteState) -> Note | None:
        return db.scalar(
            select(Note).where(Note.state == state, Note.try_at <= now()).order_by(Note.try_at, Note.id).limit(1)
        )

    def step_care(self) -> bool:
        with self.sessions.begin() as db:
            set_flag(db, "worker", "up")
            purge_audio(db, self.settings)
        self.stop.wait(20)
        return True

    def drain(self) -> None:
        """Выполняет всё, что можно сделать прямо сейчас. Нужно для проверок."""
        while any([self.step_speech(), self.step_parse(), self.step_send()]):
            pass

    def _loop(self, step) -> None:
        while not self.stop.is_set():
            try:
                busy = step()
            except Exception:
                logger.exception("сбой в цикле %s", step.__name__)
                busy = False
                self.stop.wait(5)
            if not busy:
                self.stop.wait(0.5)

    def lock(self) -> bool:
        """Не даёт запустить второй обработчик на той же базе."""
        engine = self.sessions.kw["bind"]
        if engine.dialect.name != "postgresql":
            return True
        self._lock_connection = engine.connect()
        got = self._lock_connection.scalar(text("SELECT pg_try_advisory_lock(:number)"), {"number": LOCK_NUMBER})
        self._lock_connection.commit()
        if not got:
            self.unlock()
        return bool(got)

    def unlock(self) -> None:
        if self._lock_connection is not None:
            # Не возвращаем соединение в общий запас: блокировка снимается вместе с ним
            self._lock_connection.invalidate()
            self._lock_connection.close()
            self._lock_connection = None

    def start(self) -> list[threading.Thread]:
        if not self.lock():
            raise SystemExit("Обработчик уже запущен на этой базе")
        steps = (self.step_care, self.step_speech, self.step_parse, self.step_send)
        threads = [threading.Thread(target=self._loop, args=(step,), daemon=True, name=step.__name__) for step in steps]
        for thread in threads:
            thread.start()
        return threads

    def holds_lock(self) -> bool:
        if self._lock_connection is None:  # SQLite: демо и тесты
            return True
        try:
            self._lock_connection.execute(text("SELECT 1"))
            self._lock_connection.commit()
            return True
        except DBAPIError:
            return False

    def run_forever(self) -> None:
        threads = self.start()
        # Docker останавливает контейнер этим сигналом
        signal.signal(signal.SIGTERM, lambda *_: self.stop.set())
        try:
            while not self.stop.wait(1):
                # База перезапустилась, и вместе с соединением пропала блокировка.
                # Второй обработчик уже мог её занять, поэтому выходим и начинаем заново.
                if not self.holds_lock():
                    raise SystemExit("Связь с базой прервалась, нужен перезапуск обработчика")
        except KeyboardInterrupt:
            self.stop.set()
        for thread in threads:
            thread.join(timeout=2)
        self.unlock()
