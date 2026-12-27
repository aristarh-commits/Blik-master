"""Таблицы. База одна, но каждая запись принадлежит пользователю."""
import enum
import uuid
from datetime import date as Day, datetime, timezone

from sqlalchemy import (
    JSON, Boolean, Date, DateTime, ForeignKey, Integer, String, Text, TypeDecorator, UniqueConstraint, create_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker


def now() -> datetime:
    return datetime.now(timezone.utc)


class UtcDateTime(TypeDecorator):
    """Время всегда храним в UTC и всегда отдаём с часовым поясом, в том числе из SQLite."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("время без часового пояса")
        return value.astimezone(timezone.utc)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class NoteState(enum.StrEnum):
    RECEIVED = "received"        # звук сохранён, текста ещё нет
    TRANSCRIBED = "transcribed"  # текст есть, ждёт разбора
    PARSED = "parsed"            # карточки готовы
    SILENT = "silent"            # ничего не расслышали
    FAILED = "failed"            # запись не удалось прочитать


class CardState(enum.StrEnum):
    WAITING = "waiting"
    SENDING = "sending"
    DONE = "done"
    ERROR = "error"
    REJECTED = "rejected"


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(50), unique=True)


class Key(Base):
    """Ключ телефона. Храним только отпечаток, сам ключ показываем один раз."""

    __tablename__ = "keys"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    digest: Mapped[str] = mapped_column(String(64), unique=True)
    label: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=now)
    revoked_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    user: Mapped[User] = relationship()


class Person(Base):
    __tablename__ = "people"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    # Как ещё называют, через запятую: «Марина Петровна, бухгалтер»
    aliases: Mapped[str] = mapped_column(Text, default="")
    bitrix_id: Mapped[int | None] = mapped_column(Integer)


class Note(Base):
    __tablename__ = "notes"
    __table_args__ = (UniqueConstraint("user_id", "digest"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    digest: Mapped[str] = mapped_column(String(64))
    recorded_at: Mapped[datetime] = mapped_column(UtcDateTime)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=now)
    state: Mapped[str] = mapped_column(String(20), default=NoteState.RECEIVED)
    audio_path: Mapped[str | None] = mapped_column(Text)
    seconds: Mapped[int | None] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text, default="")
    # Когда взяться снова, если прошлый раз не вышло
    try_at: Mapped[datetime] = mapped_column(UtcDateTime, default=now, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    cards: Mapped[list["Card"]] = relationship(
        back_populates="note", order_by="Card.id", cascade="all, delete-orphan"
    )


class Card(Base):
    __tablename__ = "cards"
    id: Mapped[int] = mapped_column(primary_key=True)
    note_id: Mapped[int] = mapped_column(ForeignKey("notes.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    type: Mapped[str] = mapped_column(String(20))
    title: Mapped[str] = mapped_column(Text)
    person: Mapped[str | None] = mapped_column(String(100))
    date: Mapped[Day | None] = mapped_column(Date)
    time: Mapped[str | None] = mapped_column(String(5))
    duration_min: Mapped[int | None] = mapped_column(Integer)
    quote: Mapped[str] = mapped_column(Text)
    unsure: Mapped[list[str]] = mapped_column(JSON, default=list)
    edited: Mapped[bool] = mapped_column(Boolean, default=False)
    state: Mapped[str] = mapped_column(String(20), default=CardState.WAITING, index=True)
    # Постоянный номер для Битрикса и календаря: по нему узнаём свою задачу и не создаём дубль
    uid: Mapped[str] = mapped_column(String(32), unique=True, default=lambda: uuid.uuid4().hex[:16])
    # Отправка: сколько раз начинали, когда начали впервые и что получилось
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    first_attempt_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    try_at: Mapped[datetime] = mapped_column(UtcDateTime, default=now)
    error: Mapped[str] = mapped_column(Text, default="")
    external_id: Mapped[str | None] = mapped_column(String(100))
    external_url: Mapped[str | None] = mapped_column(Text)
    note: Mapped[Note] = relationship(back_populates="cards")


class Event(Base):
    """Журнал: что сделано и когда. Текст заметок сюда не пишем."""

    __tablename__ = "events"
    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(UtcDateTime, default=now)
    user_id: Mapped[int | None] = mapped_column(Integer)
    what: Mapped[str] = mapped_column(String(50))
    ref: Mapped[str] = mapped_column(String(100), default="")


class Flag(Base):
    """Короткие пометки между сервером и обработчиком: жив ли он, доступна ли модель."""

    __tablename__ = "flags"
    name: Mapped[str] = mapped_column(String(50), primary_key=True)
    value: Mapped[str] = mapped_column(String(100))
    at: Mapped[datetime] = mapped_column(UtcDateTime)


def connect(url: str) -> sessionmaker:
    engine = create_engine(url, pool_pre_ping=True)
    Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)
