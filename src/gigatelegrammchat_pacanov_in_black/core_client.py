"""Клиент прикладных операций в процессе ядра."""

from base64 import b64encode
from typing import Literal

import httpx

CalendarDecision = Literal["confirm", "cancel"]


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

    async def _request(self, payload: dict[str, str | int]) -> tuple[str, str | None]:
        response = await self.client.post(self.url, json=payload)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("result"), str):
            raise TypeError("Некорректный ответ ядра")
        confirmation_id = data.get("confirmation_id")
        if confirmation_id is not None and not isinstance(confirmation_id, str):
            raise TypeError("Некорректный идентификатор подтверждения")
        return data["result"], confirmation_id

    async def aclose(self) -> None:
        await self.client.aclose()
