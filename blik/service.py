"""Всё, что можно сделать с заметками и карточками. Этим пользуются и телефон, и экраны.

Каждая операция принимает пользователя и видит только его данные.
"""
import hashlib
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import Settings, UserSettings
from .db import Card, CardState, Event, Flag, Key, Note, NoteState, Person, User, now
from .parse import CARD_TYPES, TITLE_LIMIT, KnownPerson, find_people

# Эти карточки уходят наружу, остальные остаются в Блике
OUTGOING = {"task", "meeting"}
AUDIO_TYPES = {".m4a": "audio/mp4", ".mp4": "audio/mp4", ".caf": "audio/x-caf", ".mp3": "audio/mpeg",
               ".wav": "audio/wav", ".aac": "audio/aac", ".ogg": "audio/ogg", ".webm": "audio/webm"}


class Problem(Exception):
    """Действие невозможно. Текст показываем человеку."""

    def __init__(self, text: str, status: int = 409):
        super().__init__(text)
        self.status = status


class NotFound(Problem):
    def __init__(self):
        super().__init__("Не найдено", 404)


@dataclass(frozen=True)
class Current:
    """Пользователь вместе со своими настройками."""

    id: int
    slug: str
    settings: UserSettings

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.settings.timezone)


def log(db: Session, what: str, user_id: int | None = None, ref: str = "") -> None:
    db.add(Event(what=what, user_id=user_id, ref=ref))


# --- Пользователи и ключи ----------------------------------------------------

def digest_of(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def sync_users(db: Session, settings: Settings) -> None:
    known = set(db.scalars(select(User.slug)))
    db.add_all(User(slug=slug) for slug in settings.users if slug not in known)
    db.flush()


def new_key(db: Session, settings: Settings, slug: str, label: str) -> str:
    if slug not in settings.users:
        raise Problem(f"В settings.toml нет раздела [users.{slug}]")
    sync_users(db, settings)
    user = db.scalar(select(User).where(User.slug == slug))
    key = secrets.token_urlsafe(32)
    db.add(Key(user_id=user.id, digest=digest_of(key), label=label))
    log(db, "key_created", user.id, label)
    return key


def user_ids(db: Session) -> dict[str, int]:
    return {user.slug: user.id for user in db.scalars(select(User).order_by(User.slug))}


def revoke_keys(db: Session, slug: str, label: str) -> int:
    keys = list(db.scalars(select(Key).join(User).where(User.slug == slug, Key.label == label, Key.revoked_at.is_(None))))
    for key in keys:
        key.revoked_at = now()
        log(db, "key_revoked", key.user_id, label)
    return len(keys)


def _current(settings: Settings, key: Key | None) -> Current | None:
    if key is None or key.revoked_at or key.user.slug not in settings.users:
        return None
    return Current(key.user_id, key.user.slug, settings.users[key.user.slug])


def by_key(db: Session, settings: Settings, raw: str) -> tuple[Current, int] | None:
    key = db.scalar(select(Key).where(Key.digest == digest_of(raw)))
    current = _current(settings, key)
    return (current, key.id) if current else None


def by_key_id(db: Session, settings: Settings, key_id: int) -> Current | None:
    return _current(settings, db.get(Key, key_id))


# --- Заметки -----------------------------------------------------------------

def add_note(
    db: Session, settings: Settings, user: Current, recorded_at: datetime,
    audio: bytes | None = None, suffix: str = ".m4a", text: str = "",
) -> tuple[Note, bool]:
    """Сохраняет запись или готовый текст. Повторная отправка возвращает прежнюю заметку."""
    text = text.strip()
    if not audio and not text:
        raise Problem("Пустая заметка", 400)
    digest = hashlib.sha256(audio or f"{recorded_at.isoformat()}\n{text}".encode()).hexdigest()
    existing = db.scalar(select(Note).where(Note.user_id == user.id, Note.digest == digest))
    if existing:
        return existing, True
    note = Note(user_id=user.id, digest=digest, recorded_at=recorded_at, text=text)
    if audio:
        suffix = suffix.lower() if suffix.lower() in AUDIO_TYPES else ".m4a"
        path = settings.app.data_dir / "audio" / str(user.id) / f"{digest}{suffix}"
        path.parent.mkdir(parents=True, exist_ok=True)
        # Сначала целиком пишем рядом, потом переименовываем: обрыв не оставит половину файла
        draft = path.with_suffix(".part")
        draft.write_bytes(audio)
        draft.replace(path)
        note.audio_path = str(path.relative_to(settings.app.data_dir))
    else:
        note.state = NoteState.TRANSCRIBED
    db.add(note)
    db.flush()
    log(db, "note_received", user.id, f"note:{note.id}")
    return note, False


def get_note(db: Session, user: Current, note_id: int) -> Note:
    note = db.get(Note, note_id)
    if note is None or note.user_id != user.id:
        raise NotFound
    return note


def can_reparse(note: Note) -> bool:
    return all(c.state in (CardState.WAITING, CardState.REJECTED) and not c.first_attempt_at for c in note.cards)


def edit_text(db: Session, user: Current, note_id: int, text: str) -> Note:
    note = get_note(db, user, note_id)
    if not can_reparse(note):
        raise Problem("Часть карточек уже отправлена, разобрать заметку заново нельзя")
    if not text.strip():
        raise Problem("Текст пустой", 400)
    note.cards.clear()
    note.text, note.state, note.attempts, note.try_at = text.strip(), NoteState.TRANSCRIBED, 0, now()
    log(db, "note_text_edited", user.id, f"note:{note.id}")
    return note


def retry_note(db: Session, user: Current, note_id: int) -> Note:
    note = get_note(db, user, note_id)
    if note.state not in (NoteState.FAILED, NoteState.SILENT) or not note.audio_path:
        raise Problem("Эту заметку повторять не нужно")
    note.state, note.attempts, note.try_at = NoteState.RECEIVED, 0, now()
    return note


def delete_note(db: Session, settings: Settings, user: Current, note_id: int) -> None:
    note = get_note(db, user, note_id)
    if any(c.state == CardState.SENDING for c in note.cards):
        raise Problem("Карточка сейчас отправляется, попробуйте через минуту")
    drop_audio(settings, note)
    db.delete(note)
    log(db, "note_deleted", user.id, f"note:{note_id}")


def drop_audio(settings: Settings, note: Note) -> None:
    if note.audio_path:
        (settings.app.data_dir / note.audio_path).unlink(missing_ok=True)
        note.audio_path = None


def purge_audio(db: Session, settings: Settings) -> int:
    """Удаляет звук старше срока хранения. Текст остаётся."""
    border = now() - timedelta(days=settings.app.keep_audio_days)
    old = list(db.scalars(select(Note).where(Note.audio_path.is_not(None), Note.created_at < border)))
    for note in old:
        drop_audio(settings, note)
    return len(old)


# --- Карточки ----------------------------------------------------------------

def get_card(db: Session, user: Current, card_id: int) -> Card:
    card = db.get(Card, card_id)
    if card is None or card.user_id != user.id:
        raise NotFound
    return card


def edit_card(
    db: Session, user: Current, card_id: int, *, type: str, title: str, person: str | None,
    date: date | None, time: str | None, duration_min: int | None,
) -> Card:
    card = get_card(db, user, card_id)
    if card.state not in (CardState.WAITING, CardState.ERROR):
        raise Problem("Эту карточку уже не изменить")
    title = " ".join(title.split())
    if type not in CARD_TYPES or not title or len(title) > TITLE_LIMIT:
        raise Problem("Проверьте вид и суть карточки", 422)
    if card.first_attempt_at and type != card.type:
        raise Problem("Отправка уже начиналась, вид карточки изменить нельзя")
    new = {"type": type, "title": title, "person": (person or "").strip()[:100] or None,
           "date": date, "time": time, "duration_min": duration_min}
    if any(getattr(card, name) != value for name, value in new.items()):
        card.edited = True
    for name, value in new.items():
        setattr(card, name, value)
    # Человек посмотрел на все поля и сохранил, сомнений больше нет
    card.unsure = []
    return card


def confirm_card(db: Session, user: Current, card_id: int) -> Card:
    card = get_card(db, user, card_id)
    if card.state not in (CardState.WAITING, CardState.ERROR):
        raise Problem("Карточка уже обработана")
    if card.type == "meeting" and not (card.date and card.time):
        raise Problem("Укажите дату и время встречи", 422)
    if card.type in OUTGOING:
        card.state, card.attempts, card.error, card.try_at = CardState.SENDING, 0, "", now()
    else:
        card.state = CardState.DONE
    log(db, "card_confirmed", user.id, f"card:{card.id}")
    return card


def reject_card(db: Session, user: Current, card_id: int) -> Card:
    card = get_card(db, user, card_id)
    if card.state not in (CardState.WAITING, CardState.ERROR):
        raise Problem("Карточка уже обработана")
    card.state = CardState.REJECTED
    log(db, "card_rejected", user.id, f"card:{card.id}")
    return card


def restore_card(db: Session, user: Current, card_id: int) -> Card:
    card = get_card(db, user, card_id)
    if card.state != CardState.REJECTED:
        raise Problem("Карточка не была отклонена")
    card.state = CardState.WAITING
    return card


# --- Люди --------------------------------------------------------------------

def people_of(db: Session, user_id: int) -> list[Person]:
    return list(db.scalars(select(Person).where(Person.user_id == user_id).order_by(Person.name)))


def known(people: list[Person]) -> list[KnownPerson]:
    return [KnownPerson(p.name, [a.strip() for a in p.aliases.split(",") if a.strip()], p.bitrix_id) for p in people]


def save_person(
    db: Session, user: Current, person_id: int | None, name: str, aliases: str, bitrix_id: int | None
) -> Person:
    name = " ".join(name.split())
    if not name or len(name) > 100:
        raise Problem("Укажите имя", 422)
    if person_id is None:
        person = Person(user_id=user.id)
        db.add(person)
    else:
        person = db.get(Person, person_id)
        if person is None or person.user_id != user.id:
            raise NotFound
    person.name, person.aliases, person.bitrix_id = name, aliases.strip()[:500], bitrix_id
    db.flush()
    return person


def delete_person(db: Session, user: Current, person_id: int) -> None:
    person = db.get(Person, person_id)
    if person is None or person.user_id != user.id:
        raise NotFound
    db.delete(person)


def responsible(card_person: str | None, people: list[KnownPerson], own_id: int | None) -> tuple[int | None, str | None]:
    """Номер исполнителя и пояснение, если задача достанется не тому, кого назвали."""
    if not card_person:
        return own_id, None
    matches = find_people(card_person, people)
    if len(matches) == 1 and matches[0].bitrix_id:
        return matches[0].bitrix_id, None
    if not matches:
        reason = f"«{card_person}» нет в списке людей"
    elif len(matches) > 1:
        reason = f"в списке несколько человек с именем «{card_person}»"
    else:
        reason = f"у «{matches[0].name}» не указан сотрудник Битрикса"
    return own_id, f"Задача достанется вам: {reason}"


# --- Пометки и счёт ----------------------------------------------------------

def set_flag(db: Session, name: str, value: str) -> None:
    db.merge(Flag(name=name, value=value, at=now()))


def flag(db: Session, name: str, max_age: timedelta) -> str | None:
    found = db.get(Flag, name)
    return found.value if found and now() - found.at <= max_age else None


def stats(db: Session, user_id: int, since: datetime) -> dict[str, int]:
    """Числа для условий готовности версии: заметки, правки, отказы, ошибки."""
    notes = select(func.count()).select_from(Note).where(Note.user_id == user_id, Note.created_at >= since)
    cards = (
        select(func.count()).select_from(Card).join(Note, Card.note_id == Note.id)
        .where(Card.user_id == user_id, Note.created_at >= since)
    )
    confirmed = cards.where(Card.state.in_([CardState.DONE, CardState.SENDING, CardState.ERROR]))
    return {
        "notes": db.scalar(notes),
        "lost": db.scalar(notes.where(Note.state == NoteState.FAILED)),
        "confirmed": db.scalar(confirmed),
        "untouched": db.scalar(confirmed.where(Card.edited.is_(False))),
        "rejected": db.scalar(cards.where(Card.state == CardState.REJECTED)),
        "errors": db.scalar(cards.where(Card.state == CardState.ERROR)),
    }


def parse_recorded(value: str, zone: ZoneInfo) -> datetime | None:
    """Понимает «2027-01-11 08-12-30», «2027-01-11T08:12:30+03:00» и имя файла с такой датой."""
    value = Path(value.strip()).stem if value.lower().endswith(tuple(AUDIO_TYPES)) else value.strip()
    head, _, tail = value.replace("T", " ").partition(" ")
    for candidate in (value, f"{head} {tail.replace('-', ':').replace('.', ':')}"):
        try:
            moment = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        moment = moment if moment.tzinfo else moment.replace(tzinfo=zone)
        moment = moment.astimezone(timezone.utc)
        # Сбитые часы или чужая дата в имени файла: лучше считать по времени приёма
        return moment if now() - timedelta(days=90) < moment < now() + timedelta(hours=26) else None
    return None
