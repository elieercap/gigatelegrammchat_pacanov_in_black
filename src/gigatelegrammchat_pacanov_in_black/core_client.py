"""Клиент прикладных операций в процессе ядра."""

from base64 import b64encode
from typing import Literal, TypedDict, cast

import httpx

CalendarDecision = Literal["confirm", "cancel"]
TodoOperation = Literal["list", "add", "complete", "reopen", "delete"]


class TodoItemView(TypedDict):
    id: int
    title: str
    done: bool


class TodoView(TypedDict):
    result: str
    items: list[TodoItemView]
    page: int
    pages: int


class CoreClient:
    def __init__(self, url: str, token: str):
        self.url = url
        self.client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}"},
            timeout=50,
            trust_env=False,
        )

    async def answer(self, text: str) -> str:
        result, _ = await self._request({"action": "answer", "text": text})
        return result

    async def answer_for_user(
        self, text: str, user_id: int, chat_id: int
    ) -> tuple[str, str | None]:
        return await self._request(
            {"action": "answer", "text": text, "user_id": user_id, "chat_id": chat_id}
        )

    async def resolve_confirmation(
        self, action: CalendarDecision, confirmation_id: str, user_id: int, chat_id: int
    ) -> str:
        result, _ = await self._request({
            "action": action,
            "confirmation_id": confirmation_id,
            "user_id": user_id,
            "chat_id": chat_id,
        })
        return result

    async def transcribe(self, audio: bytes) -> str:
        result, _ = await self._request(
            {"action": "transcribe", "audio": b64encode(audio).decode("ascii")}
        )
        return result

    async def delete_data(self, user_id: int, chat_id: int) -> str:
        result, _ = await self._request(
            {"action": "delete_data", "user_id": user_id, "chat_id": chat_id}
        )
        return result

    async def settings(self, user_id: int, chat_id: int) -> tuple[str, bool, bool]:
        data = await self._request_data({"action": "settings", "user_id": user_id, "chat_id": chat_id})
        return data["result"], data.get("show_transcript", True), data.get("is_admin", False)

    async def set_settings(
        self, user_id: int, chat_id: int, show_transcript: bool
    ) -> tuple[str, bool, bool]:
        data = await self._request_data({
            "action": "set_settings", "user_id": user_id, "chat_id": chat_id,
            "show_transcript": show_transcript,
        })
        return data["result"], data.get("show_transcript", show_transcript), data.get("is_admin", False)

    async def admin_status(self, user_id: int, chat_id: int) -> str:
        data = await self._request_data({"action": "admin_status", "user_id": user_id, "chat_id": chat_id})
        return data["result"]

    async def todo(
        self,
        operation: TodoOperation,
        user_id: int,
        chat_id: int,
        *,
        page: int = 1,
        title: str | None = None,
        item_id: int | None = None,
    ) -> TodoView:
        payload: dict[str, str | int] = {
            "action": "todo", "operation": operation,
            "user_id": user_id, "chat_id": chat_id, "page": page,
        }
        if title is not None:
            payload["title"] = title
        if item_id is not None:
            payload["item_id"] = item_id
        data = await self._request_data(payload)
        items = data.get("items")
        if (not isinstance(items, list) or not isinstance(data.get("page"), int)
                or not isinstance(data.get("pages"), int)):
            raise TypeError("Некорректный ответ ядра")
        for item in items:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), int)
                    or not isinstance(item.get("title"), str)
                    or not isinstance(item.get("done"), bool)):
                raise TypeError("Некорректный ответ ядра")
        return cast(TodoView, data)

    async def _request_data(self, payload: dict[str, str | int | bool]) -> dict[str, object]:
        response = await self.client.post(self.url, json=payload)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("result"), str):
            raise TypeError("Некорректный ответ ядра")
        for key in ("show_transcript", "is_admin"):
            if key in data and not isinstance(data[key], bool):
                raise TypeError("Некорректный ответ ядра")
        return data

    async def _request(self, payload: dict[str, str | int]) -> tuple[str, str | None]:
        data = await self._request_data(payload)
        confirmation_id = data.get("confirmation_id")
        if confirmation_id is not None and not isinstance(confirmation_id, str):
            raise TypeError("Некорректный идентификатор подтверждения")
        return data["result"], confirmation_id

    async def aclose(self) -> None:
        await self.client.aclose()
