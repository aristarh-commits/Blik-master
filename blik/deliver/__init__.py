"""Отправка подтверждённых карточек наружу."""
from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol


class TryLater(Exception):
    """Временный сбой: можно повторить."""


class Refused(Exception):
    """Повтор не поможет, нужен человек. Текст показываем пользователю."""


@dataclass(frozen=True)
class Outgoing:
    """Карточка в том виде, в каком она нужна для отправки."""

    uid: str
    title: str
    quote: str
    person: str | None
    date: date | None
    time: str | None
    duration_min: int | None
    timezone: str
    responsible_id: int | None = None
    # Когда отправку начали впервые. Есть значение — значит, задача могла уже создаться
    first_attempt_at: datetime | None = None

    @property
    def marker(self) -> str:
        return f"Блик {self.uid}"


@dataclass(frozen=True)
class Delivered:
    external_id: str
    url: str | None = None


class Tasks(Protocol):
    def send(self, card: Outgoing) -> Delivered: ...
    def employees(self) -> list[tuple[int, str]]: ...
    def healthy(self) -> bool: ...


class Meetings(Protocol):
    def send(self, card: Outgoing) -> Delivered: ...
    def healthy(self) -> bool: ...
