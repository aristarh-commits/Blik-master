"""Встречи в календарь по протоколу CalDAV: Яндекс и любой другой."""
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import caldav
from caldav.lib import error as dav_error
from icalendar import Calendar, Event

from . import Delivered, Outgoing, Refused, TryLater

DEFAULT_MINUTES = 60


def build_event(card: Outgoing) -> str:
    start = datetime.combine(card.date, time.fromisoformat(card.time), ZoneInfo(card.timezone)).astimezone(timezone.utc)
    event = Event()
    event.add("uid", f"{card.uid}@blik")
    event.add("dtstamp", datetime.now(timezone.utc))
    event.add("dtstart", start)
    event.add("dtend", start + timedelta(minutes=card.duration_min or DEFAULT_MINUTES))
    event.add("summary", card.title)
    event.add("description", f"Из голосовой заметки: «{card.quote}»")
    box = Calendar()
    box.add("prodid", "-//Blik//0.1//RU")
    box.add("version", "2.0")
    box.add_component(event)
    return box.to_ical().decode()


class CaldavMeetings:
    def __init__(self, url: str, login: str, password: str, name: str):
        self.url, self.login, self.password, self.name = url, login, password, name

    def _calendar(self, client: caldav.DAVClient) -> caldav.Calendar:
        for item in client.principal().calendars():
            if (item.get_display_name() or "").strip() == self.name:
                return item
        raise Refused(f"В календаре нет раздела «{self.name}». Создайте его и повторите")

    def _with_calendar(self, action):
        if not self.login or not self.password:
            raise Refused("Для вас не указаны логин и пароль приложения календаря")
        try:
            with caldav.DAVClient(url=self.url, username=self.login, password=self.password, timeout=20) as client:
                return action(self._calendar(client))
        except (Refused, TryLater):
            raise
        except dav_error.AuthorizationError as error:
            raise Refused("Календарь не принял логин или пароль приложения") from error
        except (dav_error.DAVError, OSError) as error:
            # Сетевые ошибки requests и niquests тоже наследуют OSError
            raise TryLater("Календарь не отвечает") from error

    def send(self, card: Outgoing) -> Delivered:
        if not card.date or not card.time:
            raise Refused("Для встречи нужны дата и время")
        body = build_event(card)
        # Номер события постоянный, поэтому повтор обновляет ту же встречу
        self._with_calendar(lambda target: target.add_event(body))
        return Delivered(f"{card.uid}@blik")

    def healthy(self) -> bool:
        try:
            self._with_calendar(lambda target: None)
            return True
        except (TryLater, Refused):
            return False
