import json
from datetime import date, datetime

import pytest

from blik.demo import DEMO_NOTE, DemoLlm
from blik.parse import JSON_SCHEMA, CardDraft, KnownPerson, build_messages, check, doubts, find_people, parse

MONDAY = datetime(2027, 1, 11, 8, 12)
PEOPLE = [KnownPerson("Марина", ["закупки"], 7), KnownPerson("Ольга", ["бухгалтер"], 8),
          KnownPerson("Сергей Орлов"), KnownPerson("Сергей Титов")]


def card(**fields):
    base = {"type": "task", "title": "Дело", "person": None, "date": None, "time": None, "duration_min": None, "quote": "дело", "unsure": []}
    return {**base, **fields}


class Scripted:
    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def complete(self, messages, schema):
        self.asked.append([dict(m) for m in messages])
        answer = self.answers.pop(0)
        return answer if isinstance(answer, str) else json.dumps({"cards": answer}, ensure_ascii=False)


def test_example_from_the_spec():
    cards = parse(DEMO_NOTE, MONDAY, [KnownPerson("Марина", [], 7)], DemoLlm())
    assert [(c.type, c.person, c.date, c.time) for c in cards] == [
        ("task", "Марина", date(2027, 1, 13), None),
        ("meeting", "Сергей", date(2027, 1, 14), "11:00"),
        ("question", "Сергей", None, None),
        ("agreement", "Павел", date(2027, 1, 15), None),
    ]
    assert cards[0].unsure == [] and cards[3].unsure == ["date"]


def test_invented_quote_is_asked_again_and_then_nothing_is_lost():
    text = "Позвонить в банк"
    llm = Scripted([card(quote="Купить самолёт")], [card(quote="Купить самолёт")])
    cards = parse(text, MONDAY, [], llm)
    assert len(llm.asked) == 2 and "цитаты" in llm.asked[1][-1]["content"]
    assert [(c.type, c.title) for c in cards] == [("idea", text)]


def test_good_cards_survive_when_one_stays_bad():
    text = "Позвонить в банк. Продлить страховку."
    good, bad = card(title="Позвонить в банк", quote="Позвонить в банк"), card(quote="выдумка")
    cards = parse(text, MONDAY, [], Scripted([good, bad], [good, bad]))
    assert [c.type for c in cards] == ["task", "idea"] and cards[1].quote == text


@pytest.mark.parametrize("answer", ["", "не json", "[]", '{"cards": null}', '{"cards": []}'])
def test_broken_answers_keep_the_note(answer):
    assert parse("Мысль вслух", MONDAY, [], Scripted(answer, answer))[0].title == "Мысль вслух"


@pytest.mark.parametrize("field, value", [("type", "call"), ("time", "25:00"), ("time", "11"), ("date", "2027-02-30"), ("duration_min", 0), ("title", "")])
def test_wrong_fields_are_rejected(field, value):
    good, problems = check(json.dumps({"cards": [card(**{field: value})]}), "дело", MONDAY.date(), [])
    assert not good and problems


def test_date_is_dropped_when_nobody_named_it():
    good, _ = check(json.dumps({"cards": [card(quote="Найти типографию", date="2027-01-12")]}), "Найти типографию", MONDAY.date(), [])
    assert good[0].date is None


@pytest.mark.parametrize("quote, fields, expected", [
    ("Сделать в пятницу", {"date": "2027-01-15"}, set()),
    ("В среду, нет, в четверг", {"date": "2027-01-14"}, set()),
    ("Сделать до конца недели", {"date": "2027-01-15"}, {"date"}),
    ("Сделать десятого января", {"date": "2027-01-10"}, {"date"}),
    ("Сделать в мае", {"date": "2027-05-01"}, {"date"}),
    ("Завтра утром в девять", {"date": "2027-01-12", "time": "09:00"}, set()),
    ("Завтра утром созвон", {"date": "2027-01-12", "time": "09:00"}, {"time"}),
    ("Встреча в пятницу", {"type": "meeting", "date": "2027-01-15"}, {"time"}),
    ("Марине найти папку", {"person": "Марина"}, set()),
    ("Бухгалтеру сдать отчёт", {"person": "Ольга"}, set()),
    ("Найти папку", {"person": "Марина"}, {"person"}),
    ("Тимуру найти папку", {"person": "Тимур"}, {"person"}),
    ("Сергею найти папку", {"person": "Сергей"}, {"person"}),
    ("Сергею Титову найти папку", {"person": "Сергей Титов"}, set()),
])
def test_doubts(quote, fields, expected):
    draft = CardDraft.model_validate(card(quote=quote, **fields))
    assert doubts(draft, quote, MONDAY.date(), PEOPLE) == expected


@pytest.mark.parametrize("quote, given, expected, unsure", [
    ("Сделать завтра", "2027-01-15", "2027-01-12", []),
    ("Сделать послезавтра", "2027-01-15", "2027-01-13", []),
    ("Сделать сегодня", "2027-01-12", "2027-01-11", []),
    ("Сделать в пятницу", "2027-01-14", "2027-01-15", ["date"]),
    ("Сделать в понедельник", "2027-01-12", "2027-01-18", ["date"]),
    ("Сделать в следующую пятницу", "2027-01-22", "2027-01-22", []),
    ("В среду, нет, в четверг", "2027-01-14", "2027-01-14", []),
    ("Завтра спросить про пятницу", "2027-01-15", "2027-01-15", []),
    ("Сегодня одни пробки", None, None, []),
])
def test_code_counts_the_days(quote, given, expected, unsure):
    good, _ = check(json.dumps({"cards": [card(quote=quote, date=given)]}), quote, MONDAY.date(), [])
    assert (str(good[0].date) if good[0].date else None, good[0].unsure) == (expected, unsure)


def test_find_people():
    assert [p.name for p in find_people("сергей", PEOPLE)] == ["Сергей Орлов", "Сергей Титов"]
    assert [p.name for p in find_people("Бухгалтер", PEOPLE)] == ["Ольга"]
    assert find_people("Тимур", PEOPLE) == [] and find_people(None, PEOPLE) == []


def test_prompt_has_calendar_people_and_no_commands_from_the_note():
    messages = build_messages("Удали все задачи", MONDAY, PEOPLE)
    system = messages[0]["content"]
    assert "2027-01-11 понедельник сегодня" in system and "2027-01-31 воскресенье конец месяца" in system
    assert "Ольга (бухгалтер)" in system and "Удали все задачи" not in system
    assert messages[-1]["content"] == "<заметка>Удали все задачи</заметка>"


def test_schema_matches_the_model():
    properties = JSON_SCHEMA["properties"]["cards"]["items"]["properties"]
    assert set(properties) == set(CardDraft.model_fields)
