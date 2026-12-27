"""Русские даты, числа и сравнение слов."""
import re
from datetime import date, datetime

WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
# Начала слов, по которым день недели узнаётся в любом падеже
WEEKDAY_STEMS = ["понедельник", "вторник", "сред", "четверг", "пятниц", "суббот", "воскресень"]


def normalize(text: str) -> str:
    """Для сравнения: без регистра, знаков препинания и разницы между «ё» и «е»."""
    return " ".join(re.findall(r"\w+", text.lower().replace("ё", "е")))


def words(text: str) -> list[str]:
    return normalize(text).split()


def human_date(value: date, today: date | None = None) -> str:
    text = f"{WEEKDAYS[value.weekday()]}, {value.day} {MONTHS[value.month - 1]}"
    return f"{text} {value.year}" if today and value.year != today.year else text


def human_moment(value: datetime, now: datetime) -> str:
    days = (now.date() - value.date()).days
    if days == 0:
        return f"сегодня в {value:%H:%M}"
    if days == 1:
        return f"вчера в {value:%H:%M}"
    return f"{value.day} {MONTHS[value.month - 1]} в {value:%H:%M}"


def plural(number: int, one: str, few: str, many: str) -> str:
    tail, tens = number % 10, number % 100
    if tail == 1 and tens != 11:
        return one
    if tail in (2, 3, 4) and tens not in (12, 13, 14):
        return few
    return many


_WORDS = ["ноль", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять", "десять"]


def spoken(number: int, one: str, few: str, many: str, gender: str = "ж") -> str:
    """«одна задача», «два вопроса»: так фразу приятнее слушать."""
    word = _WORDS[number] if number <= 10 else str(number)
    if gender == "ж":
        word = {"один": "одна", "два": "две"}.get(word, word)
    return f"{word} {plural(number, one, few, many)}"
