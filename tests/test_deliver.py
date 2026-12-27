from dataclasses import replace
from datetime import date, datetime, timezone

import caldav
import pytest

from blik.config import Bitrix
from blik.deliver import Outgoing, Refused, TryLater
from blik.deliver.bitrix import BitrixTasks
from blik.deliver.caldav_calendar import CaldavMeetings

CARD = Outgoing(uid="abc123", title="Запросить цены", quote="Марине до среды запросить цены", person="Марина",
                date=date(2027, 1, 13), time=None, duration_min=None, timezone="Asia/Yekaterinburg", responsible_id=7)


@pytest.fixture
def tasks(bitrix):
    return BitrixTasks(Bitrix(engine="webhook", domain="example.bitrix24.ru", webhook="5/secretkey"))


def test_task_is_created_with_deadline_and_marker(bitrix, tasks):
    done = tasks.send(CARD)
    fields = bitrix.tasks[0]["fields"]
    assert done.external_id == "1" and done.url.endswith("/user/7/tasks/task/view/1/")
    assert fields["TITLE"] == "Запросить цены" and int(fields["RESPONSIBLE_ID"]) == 7
    assert fields["DEADLINE"] == "2027-01-13T18:00:00+05:00"
    assert "Блик abc123" in fields["DESCRIPTION"] and "Марине до среды" in fields["DESCRIPTION"]
    assert [name for name, *_ in bitrix.calls] == ["tasks.task.add"]


def test_lost_answer_does_not_make_a_duplicate(bitrix, tasks):
    bitrix.faults = ["timeout_after"]
    with pytest.raises(TryLater):
        tasks.send(CARD)
    again = tasks.send(replace(CARD, first_attempt_at=datetime.now(timezone.utc)))
    assert again.external_id == "1" and len(bitrix.tasks) == 1


def test_second_attempt_creates_task_if_first_never_arrived(bitrix, tasks):
    bitrix.faults = ["refused"]
    with pytest.raises(TryLater):
        tasks.send(CARD)
    assert tasks.send(replace(CARD, first_attempt_at=datetime.now(timezone.utc))).external_id == "1"
    assert len(bitrix.tasks) == 1


def test_no_new_task_when_search_fails(bitrix, tasks):
    bitrix.faults = ["refused"]
    with pytest.raises(TryLater):
        tasks.send(replace(CARD, first_attempt_at=datetime.now(timezone.utc)))
    assert bitrix.tasks == []


@pytest.mark.parametrize("status, code, expected, words", [
    (503, "QUERY_LIMIT_EXCEEDED", TryLater, "перегружен"),
    (500, "INTERNAL_SERVER_ERROR", TryLater, "недоступен"),
    (401, "NO_AUTH_FOUND", Refused, "ключ"),
    (403, "insufficient_scope", Refused, "прав"),
    (402, "B24_PAID_TARIFF_REQUIRED", Refused, "тариф"),
    (400, "ERROR_CORE", Refused, "отказал"),
])
def test_errors_are_explained(bitrix, tasks, status, code, expected, words):
    bitrix.faults = [(status, {"error": code, "error_description": "описание"})]
    with pytest.raises(expected, match=words):
        tasks.send(CARD)
    assert len(bitrix.calls) == 1, "библиотека не должна повторять запрос сама"


def test_employees(tasks):
    assert tasks.employees() == [(11, "Анна Белова"), (7, "Марина Котова")]


MEETING = replace(CARD, title="Встреча с Сергеем", date=date(2027, 1, 14), time="11:00", duration_min=45, timezone="Europe/Moscow")


def events(url, name="Блик"):
    with caldav.DAVClient(url=url, username="anna", password="secret") as client:
        target = next(c for c in client.principal().calendars() if c.get_display_name() == name)
        return [e.icalendar_component for e in target.events()]


def test_meeting_goes_to_its_own_calendar_and_repeat_updates_it(caldav_server):
    target = CaldavMeetings(caldav_server, "anna", "secret", "Блик")
    target.send(MEETING)
    target.send(replace(MEETING, title="Встреча с Сергеем по серверу"))
    found = events(caldav_server)
    assert len(found) == 1 and str(found[0]["summary"]) == "Встреча с Сергеем по серверу"
    assert found[0]["dtstart"].dt == datetime(2027, 1, 14, 8, 0, tzinfo=timezone.utc)
    assert (found[0]["dtend"].dt - found[0]["dtstart"].dt).seconds == 45 * 60
    assert "attendee" not in found[0]
    assert events(caldav_server, "Личный") == []


def test_calendar_errors_are_explained(caldav_server):
    with pytest.raises(Refused, match="пароль"):
        CaldavMeetings(caldav_server, "anna", "wrong", "Блик").send(MEETING)
    with pytest.raises(Refused, match="нет раздела"):
        CaldavMeetings(caldav_server, "anna", "secret", "Другой").send(MEETING)
    with pytest.raises(TryLater):
        CaldavMeetings("http://127.0.0.1:1", "anna", "secret", "Блик").send(MEETING)
    with pytest.raises(Refused, match="не указаны"):
        CaldavMeetings(caldav_server, "", "", "Блик").send(MEETING)
