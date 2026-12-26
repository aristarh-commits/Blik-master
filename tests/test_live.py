"""То, что видно только на настоящем сервере."""
import threading
import time

import httpx
import pytest
import uvicorn
from sqlalchemy import event

from blik.app import create_app
from blik.demo import DemoTasks

from .conftest import free_port


@pytest.fixture
def live(settings, sessions, keys):
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(create_app(settings, sessions, tasks=DemoTasks()), port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join()


def test_answer_comes_after_the_data_is_saved(live, sessions, keys):
    """Иначе после нажатия кнопки страница показала бы старое состояние."""
    with httpx.Client(base_url=live) as browser:
        browser.post("/login", data={"key": keys["anna"]})
        event.listen(sessions, "before_commit", lambda session: time.sleep(0.3))
        saved = browser.post("/people", data={"name": "Марина", "aliases": "", "bitrix_id": ""})
        assert saved.status_code == 303
        assert "Марина</b>" in browser.get("/people").text
