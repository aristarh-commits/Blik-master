"""Что iPhone произносит в ответ на заметку. Коротко: человек за рулём."""
from .db import Note, NoteState
from .ru import spoken

NAMES = {
    "task": ("задача", "задачи", "задач", "ж"),
    "meeting": ("встреча", "встречи", "встреч", "ж"),
    "agreement": ("договорённость", "договорённости", "договорённостей", "ж"),
    "question": ("вопрос", "вопроса", "вопросов", "м"),
    "idea": ("идея", "идеи", "идей", "ж"),
}


def say(note: Note, llm_down: bool = False) -> str:
    if note.state == NoteState.PARSED:
        counts = {kind: sum(c.type == kind for c in note.cards) for kind in NAMES}
        parts = [spoken(count, *NAMES[kind]) for kind, count in counts.items() if count]
        return f"Понял: {', '.join(parts)}. Жду подтверждения." if parts else "Принял."
    if note.state == NoteState.SILENT:
        return "Ничего не расслышал. Запись сохранил."
    if note.state == NoteState.FAILED:
        return "Не смог прочитать запись. Файл сохранил."
    if note.state == NoteState.TRANSCRIBED and llm_down:
        return "Принял, разберу позже."
    return "Принял, разбираю."
