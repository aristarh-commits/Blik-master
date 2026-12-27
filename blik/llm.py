"""Связь с языковой моделью: vLLM, llama.cpp или любой сервер с тем же протоколом."""
import httpx

from .config import Llm as LlmSettings
from .parse import LlmRejected, LlmUnavailable


class OpenAiLlm:
    def __init__(self, settings: LlmSettings, transport: httpx.BaseTransport | None = None):
        self.settings = settings
        headers = {"Authorization": f"Bearer {settings.key}"} if settings.key else {}
        self.http = httpx.Client(
            base_url=settings.url.rstrip("/") + "/",
            headers=headers,
            timeout=httpx.Timeout(settings.timeout, connect=5),
            transport=transport,
        )

    def complete(self, messages: list[dict], schema: dict) -> str:
        body = {
            "model": self.settings.model,
            "messages": messages,
            "temperature": 0,
            "max_tokens": 4000,
            "response_format": {"type": "json_schema", "json_schema": {"name": "cards", "schema": schema, "strict": True}},
            # Рассуждения для такого разбора не нужны, а время ответа растёт в разы
            "chat_template_kwargs": {"enable_thinking": False},
        }
        try:
            response = self.http.post("chat/completions", json=body)
        except httpx.ReadTimeout as error:
            raise LlmRejected("модель не уложилась в срок") from error
        except httpx.HTTPError as error:
            raise LlmUnavailable(type(error).__name__) from error
        if response.status_code in (400, 413, 422):
            raise LlmRejected(f"{response.status_code}: {response.text[:300]}")
        if not response.is_success:
            raise LlmUnavailable(f"код {response.status_code}")
        try:
            return response.json()["choices"][0]["message"]["content"] or ""
        except (ValueError, KeyError, IndexError, TypeError) as error:
            raise LlmRejected("непонятный ответ сервера") from error

    def healthy(self) -> bool:
        try:
            return self.http.get("models", timeout=5).is_success
        except httpx.HTTPError:
            return False
