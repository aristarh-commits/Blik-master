"""Настройки из одного файла settings.toml."""
import os
import tomllib
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, field_validator, model_validator


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class App(Section):
    secret: str
    database_url: str
    data_dir: Path = Path("data")
    https: bool = True
    keep_audio_days: int = 90

    @field_validator("secret")
    @classmethod
    def long_enough(cls, value: str) -> str:
        if len(value) < 32:
            raise ValueError("нужна случайная строка не короче 32 знаков")
        return value


class Speech(Section):
    engine: str = "demo"
    model: str = "ai-sage/GigaAM-v3"
    revision: str = "e2e_rnnt"


class Llm(Section):
    engine: str = "demo"
    url: str = ""
    model: str = "qwen"
    key: str = ""
    timeout: float = 120


class Bitrix(Section):
    engine: str = "demo"
    domain: str = ""
    webhook: str = ""


class Calendar(Section):
    engine: str = "demo"
    url: str = "https://caldav.yandex.ru"


class UserSettings(Section):
    name: str
    timezone: str = "Europe/Moscow"
    bitrix_id: int | None = None
    calendar_login: str = ""
    calendar_password: str = ""
    calendar_name: str = "Блик"

    @field_validator("timezone")
    @classmethod
    def known_zone(cls, value: str) -> str:
        ZoneInfo(value)
        return value


ENGINES = {
    "speech": {"gigaam", "demo"},
    "llm": {"openai", "demo"},
    "bitrix": {"webhook", "demo"},
    "calendar": {"caldav", "demo"},
}


class Settings(Section):
    app: App
    speech: Speech = Speech()
    llm: Llm = Llm()
    bitrix: Bitrix = Bitrix()
    calendar: Calendar = Calendar()
    users: dict[str, UserSettings]

    @model_validator(mode="after")
    def known_engines(self) -> "Settings":
        for section, allowed in ENGINES.items():
            engine = getattr(self, section).engine
            if engine not in allowed:
                raise ValueError(f"[{section}] engine = {engine!r}, а можно {sorted(allowed)}")
        return self

    @property
    def demo_parts(self) -> list[str]:
        """Что сейчас работает понарошку. Показываем это на экране."""
        names = {"speech": "распознавание речи", "llm": "разбор", "bitrix": "Битрикс", "calendar": "календарь"}
        return [title for section, title in names.items() if getattr(self, section).engine == "demo"]


def load(path: str | Path | None = None) -> Settings:
    path = Path(path or os.environ.get("BLIK_SETTINGS", "settings.toml"))
    with path.open("rb") as file:
        return Settings.model_validate(tomllib.load(file))
