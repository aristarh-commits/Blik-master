"""Прогоняет проверочный набор и показывает, насколько верно разобраны заметки.

У заметки может быть text или audio: путь к записи относительно файла набора.
Звёздочка в ожидаемом поле означает «любое значение».
"""
import json
import time
from datetime import datetime
from pathlib import Path

from .parse import CardDraft, KnownPerson, Llm, parse
from .ru import normalize
from .speech import Speech

CHECKED = ("type", "person", "date", "time")


def _same(field: str, expected: dict, card: CardDraft) -> bool:
    if field == "time" and "time" not in expected:
        return True
    want = expected.get(field)
    if want == "*":
        return True
    got = getattr(card, field)
    if field == "person" and want and got:
        return normalize(got).split()[0] == normalize(want).split()[0]
    return (str(got) if got is not None else None) == want


def compare(expected: list[dict], cards: list[CardDraft]) -> dict:
    """Подбирает пары ожидаемых и полученных карточек и считает совпадения."""
    left = list(cards)
    result = {"matched": 0, "missing": [], "extra": [], "wrong": [], "fields": {name: 0 for name in CHECKED}}
    for want in expected:
        candidates = [c for c in left if normalize(want["about"]) in normalize(f"{c.title} {c.quote}")]
        if not candidates:
            result["missing"].append(want["about"] or want["type"])
            continue
        best = max(candidates, key=lambda c: sum(_same(name, want, c) for name in CHECKED))
        left.remove(best)
        result["matched"] += 1
        for name in CHECKED:
            if _same(name, want, best):
                result["fields"][name] += 1
            else:
                result["wrong"].append(f"{name}: ждали {want.get(name)}, получили {getattr(best, name)}")
        for name in want.get("unsure", []):
            if name not in best.unsure:
                result["wrong"].append(f"{name}: не помечено «уточнить»")
    result["extra"] = [f"{c.type}: {c.title}" for c in left]
    result["ok"] = not (result["missing"] or result["extra"] or result["wrong"])
    return result


def run(path: Path, llm: Llm, speech: Speech | None = None, show=print) -> float:
    data = json.loads(path.read_text(encoding="utf-8"))
    people = [KnownPerson(p["name"], p.get("aliases", [])) for p in data["people"]]
    default = data.get("recorded_at")
    good, expected_total, matched, extra, fields, times = 0, 0, 0, 0, dict.fromkeys(CHECKED, 0), []
    for note in data["notes"]:
        if "text" in note:
            text = note["text"]
        else:
            text, _ = speech.transcribe(path.parent / note["audio"])
        started = time.monotonic()
        cards = parse(text, datetime.fromisoformat(note.get("recorded_at", default)), people, llm)
        times.append(time.monotonic() - started)
        outcome = compare(note["cards"], cards)
        good += outcome["ok"]
        expected_total += len(note["cards"])
        matched += outcome["matched"]
        extra += len(outcome["extra"])
        for name in CHECKED:
            fields[name] += outcome["fields"][name]
        show(f"{'верно ' if outcome['ok'] else 'ОШИБКА'}  {note['id']}")
        if not outcome["ok"]:
            if "audio" in note:
                show(f"          услышали: {text}")
            for title, items in (("нет карточки", outcome["missing"]), ("лишняя", outcome["extra"]), ("поле", outcome["wrong"])):
                for item in items:
                    show(f"          {title}: {item}")
    total = len(data["notes"])
    names = {"type": "вид", "person": "человек", "date": "дата", "time": "время"}
    show("")
    show(f"Заметок разобрано верно: {good} из {total} ({good / total:.0%})")
    show(f"Карточек найдено: {matched} из {expected_total}, лишних: {extra}")
    show("Верно по полям: " + ", ".join(f"{names[n]} {fields[n]} из {expected_total}" for n in CHECKED))
    show(f"Время на заметку: в среднем {sum(times) / total:.0f} с, самое долгое {max(times):.0f} с")
    return good / total
