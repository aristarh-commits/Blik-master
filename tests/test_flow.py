"""Путь заметки целиком: телефон, обработчик, экраны, отправка."""
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from blik import service
from blik.config import Bitrix
from blik.db import Card, CardState, Event, Note, now
from blik.deliver import Delivered, Refused, TryLater
from blik.deliver.bitrix import BitrixTasks
from blik.demo import DEMO_NOTE
from blik.parse import LlmRejected, LlmUnavailable
from blik.speech import BadAudio
from blik.worker import Worker

from .conftest import login

RECORDED = {"recorded_at": (datetime.now() - timedelta(hours=1)).isoformat(timespec="seconds")}


def send_text(phone, text=DEMO_NOTE, slug="anna"):
    answer = phone(slug).post("/api/notes", json={"text": text, **RECORDED})
    assert answer.status_code == 200, answer.text
    return answer.json()["id"]


def cards_of(phone, note_id, slug="anna"):
    return phone(slug).get(f"/api/notes/{note_id}").json()["cards"]


def by_type(cards, kind):
    return next(c for c in cards if c["type"] == kind)


# --- Приём ---

def test_audio_to_cards(phone, worker, settings):
    answer = phone("anna").post("/api/notes", files={"file": ("2027-01-11 08-12-30.m4a", b"sound", "audio/mp4")}).json()
    assert answer["state"] == "received" and answer["say"] == "Принял, разбираю."
    assert len(list((settings.app.data_dir / "audio").rglob("*.m4a"))) == 1
    worker.drain()
    note = phone("anna").get(f"/api/notes/{answer['id']}").json()
    assert note["say"] == "Понял: одна задача, одна встреча, одна договорённость, один вопрос. Жду подтверждения."
    assert [c["state"] for c in note["cards"]] == ["waiting"] * 4


def test_same_file_twice_is_one_note(phone, sessions):
    first, second = (phone("anna").post("/api/notes", files={"file": ("a.m4a", b"sound")}).json() for _ in range(2))
    assert first["id"] == second["id"] and not first["repeated"] and second["repeated"]
    # Такая же запись другого человека — отдельная заметка
    assert phone("boris").post("/api/notes", files={"file": ("a.m4a", b"sound")}).json()["id"] != first["id"]


def test_raw_body_and_empty_note(web, keys):
    headers = {"Authorization": f"Bearer {keys['anna']}", "Content-Type": "audio/mp4"}
    assert web.post("/api/notes?name=x.m4a", content=b"sound", headers=headers).json()["state"] == "received"
    assert web.post("/api/notes", content=b"", headers=headers).status_code == 400


def test_too_large(web, keys, monkeypatch):
    monkeypatch.setattr("blik.app.MAX_AUDIO", 1000)
    headers = {"Authorization": f"Bearer {keys['anna']}", "Content-Type": "audio/mp4"}
    assert web.post("/api/notes", content=b"x" * 2000, headers=headers).status_code == 413
    assert web.post("/api/notes", content=iter([b"x" * 600, b"x" * 600]), headers=headers).status_code == 413


def test_recorded_at_uses_the_zone_of_the_user():
    zone = ZoneInfo("Asia/Yekaterinburg")
    local = datetime.now(zone).replace(microsecond=0) - timedelta(days=2)
    for value in (local.strftime("%Y-%m-%d %H-%M-%S.m4a"), local.isoformat(), local.replace(tzinfo=None).isoformat()):
        assert service.parse_recorded(value, zone) == local
    assert service.parse_recorded("Новая запись 5.m4a", zone) is None
    assert service.parse_recorded("1999-01-01 10-00-00.m4a", zone) is None


# --- Доступ ---

def test_strangers_get_nothing(web, phone, worker, keys):
    note_id = send_text(phone)
    worker.drain()
    card_id = cards_of(phone, note_id)[0]["id"]
    assert web.post("/api/notes", json={"text": "x"}).status_code == 401
    assert web.post("/api/notes", json={"text": "x"}, headers={"Authorization": "Bearer nope"}).status_code == 401
    boris = phone("boris")
    assert boris.get(f"/api/notes/{note_id}").status_code == 404
    assert boris.post(f"/api/cards/{card_id}/confirm").status_code == 404
    assert boris.patch(f"/api/cards/{card_id}", json={"title": "Чужое"}).status_code == 404
    assert web.get("/", follow_redirects=False).headers["location"] == "/login"
    with login(web, keys["boris"]):
        assert web.get(f"/notes/{note_id}").status_code == 404
        assert web.get(f"/cards/{card_id}").status_code == 404
        assert web.post(f"/notes/{note_id}/delete").status_code == 404
        assert DEMO_NOTE[:20] not in web.get("/notes").text


def test_revoked_key_stops_working_everywhere(web, phone, keys, sessions):
    with login(web, keys["anna"]):
        assert web.get("/").status_code == 200
        with sessions.begin() as db:
            assert service.revoke_keys(db, "anna", "тест") == 1
        assert web.get("/", follow_redirects=False).status_code == 303
        assert phone("anna").post("/api/notes", json={"text": "x"}).status_code == 401


def test_forms_from_other_sites_are_refused(web, keys):
    with login(web, keys["anna"]):
        assert web.post("/notes", data={"text": "x"}, headers={"Origin": "https://evil.example"}).status_code == 403
        assert web.post("/notes", data={"text": "x"}, headers={"Origin": "http://testserver"}).status_code == 200


def test_text_of_notes_is_not_logged(phone, worker, sessions, caplog):
    note_id = send_text(phone)
    worker.drain()
    with sessions() as db:
        journal = " ".join(f"{e.what} {e.ref}" for e in db.scalars(select(Event)))
    assert f"note:{note_id}" in journal and "поддон" not in journal + caplog.text


# --- Карточки ---

def test_nothing_leaves_without_confirmation(phone, worker):
    note_id = send_text(phone)
    worker.drain()
    assert worker.tasks.sent == {} and worker.meetings["anna"].sent == {}
    cards = cards_of(phone, note_id)
    for card in cards:
        phone("anna").post(f"/api/cards/{card['id']}/confirm")
    worker.drain()
    assert {c["state"] for c in cards_of(phone, note_id)} == {"done"}
    assert len(worker.tasks.sent) == 1 and len(worker.meetings["anna"].sent) == 1 and worker.meetings["boris"].sent == {}


def test_confirm_twice_sends_once(phone, worker):
    card = by_type(cards_of(phone, _parsed(phone, worker)), "task")
    assert phone("anna").post(f"/api/cards/{card['id']}/confirm").status_code == 200
    assert phone("anna").post(f"/api/cards/{card['id']}/confirm").status_code == 409
    worker.drain()
    assert phone("anna").post(f"/api/cards/{card['id']}/confirm").status_code == 409
    assert len(worker.tasks.sent) == 1


def _parsed(phone, worker, text=DEMO_NOTE):
    note_id = send_text(phone, text)
    worker.drain()
    return note_id


def test_meeting_needs_date_and_time(phone, worker):
    card = by_type(cards_of(phone, _parsed(phone, worker)), "meeting")
    anna = phone("anna")
    assert anna.patch(f"/api/cards/{card['id']}", json={"time": None}).json()["time"] is None
    assert anna.post(f"/api/cards/{card['id']}/confirm").status_code == 422
    assert anna.patch(f"/api/cards/{card['id']}", json={"time": "99:00"}).status_code == 422
    anna.patch(f"/api/cards/{card['id']}", json={"time": "12:30"})
    assert anna.post(f"/api/cards/{card['id']}/confirm").json()["state"] == "sending"
    worker.drain()
    assert next(iter(worker.meetings["anna"].sent.values())).time == "12:30"


def test_responsible_person(phone, worker, sessions, settings):
    card = by_type(cards_of(phone, _parsed(phone, worker)), "task")
    with sessions.begin() as db:
        anna = service.by_key(db, settings, phone("anna").headers["Authorization"][7:])[0]
        service.save_person(db, anna, None, "Марина Котова", "", 7)
    phone("anna").post(f"/api/cards/{card['id']}/confirm")
    worker.drain()
    assert next(iter(worker.tasks.sent.values())).responsible_id == 7


def test_unknown_person_means_the_author(phone, worker, web, keys):
    card = by_type(cards_of(phone, _parsed(phone, worker)), "task")
    with login(web, keys["anna"]):
        assert "Задача достанется вам: «Марина» нет в списке людей" in web.get("/").text
    phone("anna").post(f"/api/cards/{card['id']}/confirm")
    worker.drain()
    assert next(iter(worker.tasks.sent.values())).responsible_id == 11


# --- Сбои ---

class Broken:
    """Отправка с заранее заданными неудачами."""

    def __init__(self, *failures):
        self.failures, self.seen = list(failures), []

    def send(self, card):
        self.seen.append(card)
        if self.failures:
            raise self.failures.pop(0)
        return Delivered("42")


def _confirm_task(phone, worker):
    card = by_type(cards_of(phone, _parsed(phone, worker)), "task")
    phone("anna").post(f"/api/cards/{card['id']}/confirm")
    return card["id"]


def _state(sessions, card_id):
    with sessions() as db:
        card = db.get(Card, card_id)
        return card.state, card.error


def test_three_attempts_then_error_then_manual_retry(phone, worker, sessions, due):
    worker.tasks = Broken(*[TryLater("Битрикс не отвечает")] * 3)
    card_id = _confirm_task(phone, worker)
    for expected in (CardState.SENDING, CardState.SENDING, CardState.ERROR):
        due()
        worker.drain()
        assert _state(sessions, card_id) == (expected, "Битрикс не отвечает")
    assert worker.tasks.seen[0].first_attempt_at is None and worker.tasks.seen[1].first_attempt_at
    phone("anna").post(f"/api/cards/{card_id}/confirm")
    worker.drain()
    assert _state(sessions, card_id) == (CardState.DONE, "")
    assert worker.tasks.seen[3].first_attempt_at, "перед ручным повтором тоже нужно искать созданную задачу"


def test_refusal_is_not_repeated(phone, worker, sessions, due):
    worker.tasks = Broken(Refused("Битрикс не принял ключ"))
    card_id = _confirm_task(phone, worker)
    worker.drain(), due(), worker.drain()
    assert _state(sessions, card_id) == (CardState.ERROR, "Битрикс не принял ключ") and len(worker.tasks.seen) == 1


def test_crash_in_the_middle_of_sending_leaves_one_task(phone, worker, sessions, settings, bitrix, due):
    """Сервер упал сразу после того, как Битрикс создал задачу."""
    real = BitrixTasks(Bitrix(engine="webhook", domain="example.bitrix24.ru", webhook="5/key"))

    class PowerCut(BaseException):
        pass

    class Dying:
        def send(self, card):
            real.send(card)
            raise PowerCut

    worker.tasks = Dying()
    card_id = _confirm_task(phone, worker)
    with pytest.raises(PowerCut):
        worker.drain()
    assert len(bitrix.tasks) == 1 and _state(sessions, card_id)[0] == CardState.SENDING
    due()
    restarted = Worker(settings, sessions, worker.speech, worker.llm, real, worker.meetings)
    restarted.drain()
    assert _state(sessions, card_id)[0] == CardState.DONE and len(bitrix.tasks) == 1


def test_model_is_off_then_on(phone, worker, web, due):
    working = worker.llm

    class Off:
        def complete(self, messages, schema):
            raise LlmUnavailable("выключена")

    worker.llm = Off()
    note_id = _parsed(phone, worker)
    note = phone("anna").get(f"/api/notes/{note_id}").json()
    assert note["state"] == "transcribed" and note["say"] == "Принял, разберу позже." and note["text"] == DEMO_NOTE
    worker.llm = working
    due()
    worker.drain()
    assert len(cards_of(phone, note_id)) == 4


def test_model_that_never_copes_keeps_the_whole_note(phone, worker, due):
    class Hopeless:
        def complete(self, messages, schema):
            raise LlmRejected("слишком длинно")

    worker.llm = Hopeless()
    note_id = send_text(phone, "Длинная мысль")
    for _ in range(3):
        due()
        worker.drain()
    assert [(c["type"], c["title"]) for c in cards_of(phone, note_id)] == [("idea", "Длинная мысль")]


@pytest.mark.parametrize("result, state, words", [
    ("   ", "silent", "Ничего не расслышал"), (BadAudio("мусор"), "failed", "Не смог прочитать"),
])
def test_unreadable_audio(phone, worker, settings, result, state, words):
    class Speech:
        def transcribe(self, path):
            if isinstance(result, Exception):
                raise result
            return result, 3

    worker.speech = Speech()
    note_id = phone("anna").post("/api/notes", files={"file": ("a.m4a", b"noise")}).json()["id"]
    worker.drain()
    note = phone("anna").get(f"/api/notes/{note_id}").json()
    assert note["state"] == state and words in note["say"]
    assert list((settings.app.data_dir / "audio").rglob("*.m4a")), "запись должна остаться"


def test_text_edited_while_the_model_was_thinking(phone, worker, web, keys):
    note_id = send_text(phone, "Старый текст")
    slow = worker.llm

    class Slow:
        def complete(self, messages, schema):
            if "Старый текст" in messages[-1]["content"]:
                assert web.post(f"/notes/{note_id}/text", data={"text": "Новый текст"}, follow_redirects=False).status_code == 303
            return slow.complete(messages, schema)

    worker.llm = Slow()
    with login(web, keys["anna"]):
        worker.drain()
    assert [c["title"] for c in cards_of(phone, note_id)] == ["Новый текст"]


# --- Экраны ---

def test_screens(web, phone, worker, keys):
    note_id = _parsed(phone, worker)
    with login(web, keys["anna"]):
        today = web.get("/").text
        assert "Запросить цены на поддоны" in today and "Уточните" in today
        for path in ("/", "/notes", f"/notes/{note_id}", "/people"):
            page = web.get(path)
            assert page.status_code == 200 and "Имитация" in page.text
        agreement = by_type(cards_of(phone, note_id), "agreement")
        form = web.get(f"/cards/{agreement['id']}").text
        assert "уточните" in form and 'value="Павел"' in form
        saved = web.post(f"/cards/{agreement['id']}", data={"type": "agreement", "title": "Павел пришлёт УПД", "person": "Павел",
                                                             "date": "", "time": "", "duration_min": "", "action": "confirm"})
        assert saved.status_code == 200 and "Павел пришлёт УПД" in saved.text
        assert by_type(cards_of(phone, note_id), "agreement")["state"] == "done"
        # Одна карточка сохранена, поэтому заново разобрать заметку уже нельзя
        assert web.post(f"/notes/{note_id}/text", data={"text": "x"}).status_code == 409


def test_text_from_the_note_is_escaped(web, phone, worker, keys):
    note_id = _parsed(phone, worker, '<script>alert(1)</script> "кавычки"')
    with login(web, keys["anna"]):
        for path in ("/", "/notes", f"/notes/{note_id}"):
            assert "<script>alert" not in web.get(path).text


def test_reject_restore_and_stats(web, phone, worker, keys, sessions):
    cards = cards_of(phone, _parsed(phone, worker))
    anna = phone("anna")
    with login(web, keys["anna"]):
        web.post(f"/cards/{cards[0]['id']}/reject")
        assert web.post(f"/cards/{cards[0]['id']}/restore").status_code == 200
        anna.post(f"/api/cards/{cards[0]['id']}/reject")
        anna.post(f"/api/cards/{cards[2]['id']}/confirm")
        anna.patch(f"/api/cards/{cards[3]['id']}", json={"title": "Другое"})
        anna.post(f"/api/cards/{cards[3]['id']}/confirm")
        assert "Из них без правок" in web.get("/people").text
    with sessions() as db:
        numbers = service.stats(db, service.user_ids(db)["anna"], now() - timedelta(days=1))
    assert numbers == {"notes": 1, "lost": 0, "confirmed": 2, "untouched": 1, "rejected": 1, "errors": 0}


def test_people_screen(web, keys):
    with login(web, keys["anna"]):
        assert "Марина Примерова" in web.get("/people").text
        web.post("/people", data={"name": "Марина", "aliases": "закупки", "bitrix_id": "2"})
        assert "закупки" in web.get("/people").text
        assert web.post("/people", data={"name": "Марина", "bitrix_id": "два"}).status_code == 422
    with login(web, keys["boris"]):
        assert "закупки" not in web.get("/people").text


def test_audio_and_deletion(web, phone, worker, keys, settings):
    note_id = phone("anna").post("/api/notes", files={"file": ("a.m4a", b"0123456789")}).json()["id"]
    worker.drain()
    with login(web, keys["anna"]):
        part = web.get(f"/notes/{note_id}/audio", headers={"Range": "bytes=2-4"})
        assert part.status_code == 206 and part.content == b"234"
        assert web.post(f"/notes/{note_id}/delete").status_code == 200
        assert web.get(f"/notes/{note_id}").status_code == 404
    assert not list((settings.app.data_dir / "audio").rglob("*.m4a"))


def test_old_audio_is_removed_but_text_stays(phone, worker, sessions, settings):
    note_id = phone("anna").post("/api/notes", files={"file": ("a.m4a", b"sound")}).json()["id"]
    worker.drain()
    with sessions.begin() as db:
        assert service.purge_audio(db, settings) == 0
        db.get(Note, note_id).created_at = datetime.now(timezone.utc) - timedelta(days=91)
    with sessions.begin() as db:
        assert service.purge_audio(db, settings) == 1
    assert phone("anna").get(f"/api/notes/{note_id}").json()["text"] == DEMO_NOTE
    assert not list((settings.app.data_dir / "audio").rglob("*.m4a"))


def test_health(web, sessions):
    assert web.get("/health").json()["parts"] == {"db": True, "worker": False}
    with sessions.begin() as db:
        service.set_flag(db, "worker", "up")
    assert web.get("/health").json()["ok"] is True


def test_database_is_down(web, phone, sessions, monkeypatch):
    anna = phone("anna")

    def fail(*args, **extra):
        raise OperationalError("SELECT 1", {}, Exception("нет связи"))

    monkeypatch.setattr("sqlalchemy.orm.Session.execute", fail)
    monkeypatch.setattr("sqlalchemy.orm.Session.scalar", fail)
    monkeypatch.setattr("sqlalchemy.orm.Session.scalars", fail)
    answer = anna.post("/api/notes", json={"text": "x"})
    assert answer.status_code == 503 and "База недоступна" in answer.json()["error"]


def test_only_one_worker_on_postgres(worker, settings, sessions):
    if sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("нужен PostgreSQL")
    other = Worker(settings, sessions, None, None, None, {})
    assert worker.lock() and not other.lock()
    worker.unlock()
    assert other.lock()
    other.unlock()


def test_worker_quits_when_it_loses_the_lock(worker, sessions):
    """После перезапуска базы блокировка пропадает, и рядом мог бы заработать второй обработчик."""
    if sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("нужен PostgreSQL")

    def restart_database():
        with sessions.begin() as db:
            db.execute(text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid <> pg_backend_pid() AND datname = current_database()"))

    timer = threading.Timer(1.5, restart_database)
    timer.start()
    with pytest.raises(SystemExit, match="Связь с базой"):
        worker.run_forever()
    timer.join()
    worker.stop.set()


def test_loops_work_in_threads(phone, worker, sessions):
    worker.start()
    note_id = send_text(phone)
    try:
        for _ in range(100):
            if phone("anna").get(f"/api/notes/{note_id}").json()["state"] == "parsed":
                break
            threading.Event().wait(0.1)
        assert len(cards_of(phone, note_id)) == 4
    finally:
        worker.stop.set()
        threading.Event().wait(1)
