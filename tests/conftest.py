import json
import os
import re
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import httpx
import pytest
import requests
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from blik import config, service
from blik.app import create_app
from blik.db import connect
from blik.demo import DemoLlm, DemoMeetings, DemoSpeech, DemoTasks
from blik.worker import Worker


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def settings(tmp_path):
    # BLIK_TEST_DB=postgresql+psycopg://… прогоняет те же проверки на PostgreSQL
    url = os.environ.get("BLIK_TEST_DB") or f"sqlite:///{tmp_path / 'test.db'}"
    if not url.startswith("sqlite"):
        engine = create_engine(url)
        with engine.begin() as db:
            db.execute(text("DROP SCHEMA public CASCADE"))
            db.execute(text("CREATE SCHEMA public"))
        engine.dispose()
    return config.Settings.model_validate({
        "app": {"secret": "s" * 32, "database_url": url, "data_dir": str(tmp_path), "https": False},
        "users": {
            "anna": {"name": "Анна", "bitrix_id": 11, "timezone": "Europe/Moscow"},
            "boris": {"name": "Борис", "bitrix_id": 12, "timezone": "Asia/Yekaterinburg"},
        },
    })


@pytest.fixture
def sessions(settings):
    maker = connect(settings.app.database_url)
    yield maker
    maker.kw["bind"].dispose()


@pytest.fixture
def keys(settings, sessions):
    with sessions.begin() as db:
        return {slug: service.new_key(db, settings, slug, "тест") for slug in settings.users}


@pytest.fixture
def worker(settings, sessions):
    worker = Worker(settings, sessions, DemoSpeech(), DemoLlm(), DemoTasks(), {slug: DemoMeetings() for slug in settings.users})
    yield worker
    worker.unlock()


@pytest.fixture
def web(settings, sessions, keys, monkeypatch):
    monkeypatch.setattr("blik.app.WAIT_SECONDS", 0)
    with TestClient(create_app(settings, sessions, tasks=DemoTasks())) as client:
        yield client


@pytest.fixture
def phone(web, keys):
    """Запросы с телефона: phone("anna").post(…)"""

    class Phone:
        def __init__(self, slug):
            self.headers = {"Authorization": f"Bearer {keys[slug]}"}

        def __getattr__(self, method):
            return lambda url, **extra: getattr(web, method)(url, headers=self.headers, **extra)

    return Phone


@pytest.fixture
def due(sessions):
    """Делает вид, что паузы между попытками уже прошли."""
    def skip():
        with sessions.begin() as db:
            past = datetime.now(timezone.utc) - timedelta(minutes=1)
            for table in ("notes", "cards"):
                db.execute(text(f"UPDATE {table} SET try_at = :past"), {"past": past if db.bind.dialect.name == "postgresql" else past.replace(tzinfo=None)})
    return skip


class FakeBitrix:
    """Битрикс на уровне сети: настоящая библиотека ходит сюда вместо интернета."""

    def __init__(self):
        self.tasks, self.calls, self.faults = [], [], []

    @staticmethod
    def _unflatten(body):
        """Библиотека шлёт JSON или форму вида fields[TITLE]=…"""
        if not body:
            return {}
        body = body.decode() if isinstance(body, bytes) else body
        try:
            return json.loads(body)
        except ValueError:
            data = {}
            for name, values in parse_qs(body).items():
                parts = re.findall(r"[^\[\]]+", name)
                spot = data
                for part in parts[:-1]:
                    spot = spot.setdefault(part, {})
                spot[parts[-1]] = values[-1]
            return data

    def send(self, adapter, request, **extra):
        method = request.url.split("?")[0].rsplit("/", 1)[-1].removesuffix(".json")
        data = self._unflatten(request.body)
        self.calls.append((method, data, request.url))
        fault = self.faults.pop(0) if self.faults else None
        if fault == "refused":
            raise requests.ConnectionError("нет связи")
        if isinstance(fault, tuple):
            return self._reply(request, fault[1], fault[0])
        answer = self._answer(method, data)
        if fault == "timeout_after":  # задача создана, а ответ потерялся
            raise requests.ReadTimeout("нет ответа")
        return self._reply(request, answer)

    def _answer(self, method, data):
        if method == "tasks.task.add":
            task = {"id": str(len(self.tasks) + 1), "createdDate": datetime.now(timezone.utc).isoformat(), "fields": data["fields"]}
            self.tasks.append(task)
            return {"result": {"task": {"id": task["id"], "title": data["fields"]["TITLE"]}}, "time": self._time()}
        if method == "tasks.task.list":
            rows = [{"id": t["id"], "description": t["fields"]["DESCRIPTION"]} for t in reversed(self.tasks)]
            start = int(data.get("start") or 0)
            return {"result": {"tasks": rows[start:start + 50]}, "total": len(rows), "time": self._time()}
        if method == "user.get":
            return {"result": [{"ID": "7", "NAME": "Марина", "LAST_NAME": "Котова", "ACTIVE": True},
                               {"ID": "11", "NAME": "Анна", "LAST_NAME": "Белова", "ACTIVE": True}], "total": 2, "time": self._time()}
        raise AssertionError(f"неизвестный метод {method}")

    @staticmethod
    def _time():
        moment = datetime.now(timezone.utc).isoformat()
        return {"start": 1.0, "finish": 1.1, "duration": 0.1, "processing": 0.1, "date_start": moment, "date_finish": moment,
                "operating": 0, "operating_reset_at": 0}

    @staticmethod
    def _reply(request, payload, status=200):
        response = requests.Response()
        response.status_code, response.request, response.url = status, request, request.url
        response._content = json.dumps(payload).encode()
        response.headers["Content-Type"] = "application/json"
        return response


@pytest.fixture
def bitrix(monkeypatch):
    fake = FakeBitrix()
    monkeypatch.setattr("requests.adapters.HTTPAdapter.send", lambda adapter, request, **extra: fake.send(adapter, request, **extra))
    return fake


@pytest.fixture(scope="session")
def caldav_server(tmp_path_factory):
    """Настоящий сервер CalDAV (Radicale) с разделом «Блик»."""
    folder, port = tmp_path_factory.mktemp("radicale"), free_port()
    (folder / "users").write_text("anna:secret\n")
    process = subprocess.Popen(
        [sys.executable, "-m", "radicale", "--server-hosts", f"127.0.0.1:{port}", "--auth-type", "htpasswd",
         "--auth-htpasswd-filename", str(folder / "users"), "--auth-htpasswd-encryption", "plain", "--auth-delay", "0",
         "--storage-filesystem-folder", str(folder / "data")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            httpx.get(url)
            break
        except httpx.HTTPError:
            time.sleep(0.2)
    import caldav

    with caldav.DAVClient(url=url, username="anna", password="secret") as client:
        client.principal().make_calendar(name="Личный")
        client.principal().make_calendar(name="Блик")
    yield url
    process.terminate()
    process.wait()


@contextmanager
def login(web, key):
    assert web.post("/login", data={"key": key}, follow_redirects=False).status_code == 303
    yield web
    web.post("/logout")
