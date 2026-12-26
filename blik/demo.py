"""Имитации для показа без сервера с моделью, Битрикса и календаря.

Включаются только явно, строкой engine = "demo" в настройках. На экране в это
время видно предупреждение.
"""
import json
from datetime import timedelta
from pathlib import Path

from .deliver import Delivered, Outgoing
from .parse import whole_note
from .ru import normalize

DEMO_NOTE = (
    "Марине до среды запросить цены на поддоны у двух поставщиков. В четверг в одиннадцать встреча с Сергеем "
    "по серверу, на час. Спросить у него, кто платит за лицензии. С Павлом договорились, что документы пришлёт "
    "до конца недели."
)


class DemoSpeech:
    """Любая запись «распознаётся» как один и тот же пример."""

    def transcribe(self, path: Path) -> tuple[str, int]:
        return DEMO_NOTE, 24


class DemoLlm:
    """Разбирает только пример. Любую другую заметку сохраняет целиком как идею."""

    def complete(self, messages: list[dict], schema: dict) -> str:
        text = messages[-1]["content"].removeprefix("<заметка>").removesuffix("</заметка>")
        if normalize(text) != normalize(DEMO_NOTE):
            return json.dumps({"cards": [whole_note(text).model_dump(mode="json")]}, ensure_ascii=False)
        days = [line.split() for line in messages[0]["content"].splitlines() if line[:2] == "20"]

        def nearest(weekday: str) -> str:
            return next(day[0] for day in days[1:] if day[1] == weekday)

        base = {"date": None, "time": None, "duration_min": None, "unsure": []}
        return json.dumps({"cards": [
            {**base, "quote": "Марине до среды запросить цены на поддоны у двух поставщиков", "type": "task",
             "title": "Запросить цены на поддоны у двух поставщиков", "person": "Марина", "date": nearest("среда")},
            {**base, "quote": "В четверг в одиннадцать встреча с Сергеем по серверу, на час", "type": "meeting",
             "title": "Встреча с Сергеем по серверу", "person": "Сергей", "date": nearest("четверг"),
             "time": "11:00", "duration_min": 60},
            {**base, "quote": "Спросить у него, кто платит за лицензии", "type": "question",
             "title": "Кто платит за лицензии?", "person": "Сергей"},
            {**base, "quote": "С Павлом договорились, что документы пришлёт до конца недели", "type": "agreement",
             "title": "Павел пришлёт документы", "person": "Павел", "date": nearest("пятница")},
        ]}, ensure_ascii=False)

    def healthy(self) -> bool:
        return True


class DemoTasks:
    def __init__(self):
        self.sent: dict[str, Outgoing] = {}

    def send(self, card: Outgoing) -> Delivered:
        self.sent[card.uid] = card
        return Delivered(f"demo-{len(self.sent)}")

    def employees(self) -> list[tuple[int, str]]:
        return [(1, "Иван Примеров"), (2, "Марина Примерова"), (3, "Сергей Образцов")]

    def healthy(self) -> bool:
        return True


class DemoMeetings(DemoTasks):
    pass
