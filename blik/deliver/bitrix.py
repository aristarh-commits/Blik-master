"""Задачи в Битрикс24 через входящий вебхук."""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from b24pysdk import BitrixWebhook, Client
from b24pysdk.errors import BitrixBaseAPIError, BitrixRequestError, BitrixResponseError, BitrixSDKException

from ..config import Bitrix as BitrixSettings
from . import Delivered, Outgoing, Refused, TryLater

# Срок без времени ставим на конец рабочего дня
END_OF_DAY = time(18, 0)
PAGE = 50
SEARCH_PAGES = 10


def _translate(error: BitrixSDKException) -> Exception:
    """Из ошибки библиотеки делаем понятную человеку."""
    if isinstance(error, BitrixRequestError):
        return TryLater("Битрикс не отвечает")
    if isinstance(error, BitrixResponseError):
        code = int(getattr(error, "status_code", 0) or 0)
        name = str(getattr(error, "error", "") or "").upper()
        if code >= 500 or code == 429 or "LIMIT" in name:
            return TryLater("Битрикс перегружен или недоступен")
        if code == 402 or "PAYMENT" in name or "PAID" in name or "SUBSCRIPTION" in name:
            return Refused("Для этого Битрикса нужен платный тариф или подписка")
        if code in (401, 403):
            return Refused("Битрикс не принял ключ вебхука или у него нет прав на задачи")
        if isinstance(error, BitrixBaseAPIError):
            details = str(getattr(error, "error_description", "") or name or code)
            return Refused(f"Битрикс отказал: {details[:200]}")
        return TryLater("Битрикс ответил непонятно")
    return Refused(f"Ошибка при обращении к Битриксу: {type(error).__name__}")


class BitrixTasks:
    def __init__(self, settings: BitrixSettings):
        self.domain = settings.domain
        self.owner_id = int(settings.webhook.split("/")[0])
        token = BitrixWebhook(domain=settings.domain, webhook_token=settings.webhook)
        # Повторяем сами: перед повтором нужно убедиться, что задача ещё не создана
        self.client = Client(token, max_retries=1)

    def _call(self, request):
        try:
            return request.result
        except BitrixSDKException as error:
            raise _translate(error) from error

    def _url(self, responsible_id: int, task_id: str) -> str:
        return f"https://{self.domain}/company/personal/user/{responsible_id}/tasks/task/view/{task_id}/"

    def find(self, card: Outgoing) -> str | None:
        """Ищет задачу, созданную прошлой попыткой, по метке в описании."""
        since = card.first_attempt_at - timedelta(minutes=10)
        for page in range(SEARCH_PAGES):
            result = self._call(self.client.tasks.task.list(
                order={"ID": "desc"},
                filter={"CREATED_BY": self.owner_id, ">=CREATED_DATE": since.isoformat(timespec="seconds")},
                select=["ID", "DESCRIPTION"],
                start=page * PAGE,
            ))
            tasks = result.get("tasks", []) if isinstance(result, dict) else []
            for task in tasks:
                if card.marker in str(task.get("description") or task.get("DESCRIPTION") or ""):
                    return str(task.get("id") or task.get("ID"))
            if len(tasks) < PAGE:
                return None
        raise Refused("Не удалось проверить, создана ли задача. Посмотрите в Битриксе и повторите")

    def send(self, card: Outgoing) -> Delivered:
        if not card.responsible_id:
            raise Refused("Не указан ваш номер сотрудника в Битриксе")
        if card.first_attempt_at and (found := self.find(card)):
            return Delivered(found, self._url(card.responsible_id, found))
        fields = {
            "TITLE": card.title,
            "DESCRIPTION": f"Из голосовой заметки: «{card.quote}»\n\n{card.marker}",
            "RESPONSIBLE_ID": card.responsible_id,
        }
        if card.date:
            at = time.fromisoformat(card.time) if card.time else END_OF_DAY
            deadline = datetime.combine(card.date, at, ZoneInfo(card.timezone))
            fields["DEADLINE"] = deadline.isoformat(timespec="seconds")
        result = self._call(self.client.tasks.task.add(fields=fields))
        try:
            task_id = str(result["task"]["id"])
        except (KeyError, TypeError) as error:
            raise TryLater("Битрикс не сообщил номер задачи") from error
        return Delivered(task_id, self._url(card.responsible_id, task_id))

    def employees(self) -> list[tuple[int, str]]:
        found: list[tuple[int, str]] = []
        for page in range(SEARCH_PAGES):
            rows = self._call(self.client.user.get(filter={"ACTIVE": True}, start=page * PAGE)) or []
            for row in rows:
                name = " ".join(filter(None, [row.get("NAME"), row.get("LAST_NAME")])).strip()
                found.append((int(row["ID"]), name or str(row.get("EMAIL") or row["ID"])))
            if len(rows) < PAGE:
                break
        return sorted(found, key=lambda pair: pair[1].lower())

    def healthy(self) -> bool:
        try:
            self._call(self.client.tasks.task.list(filter={"ID": 0}, select=["ID"]))
            return True
        except (TryLater, Refused):
            return False
