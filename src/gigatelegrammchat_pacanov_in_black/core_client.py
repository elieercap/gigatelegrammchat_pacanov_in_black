"""Клиент прикладных операций в процессе ядра."""

from base64 import b64encode

import httpx


class CoreClient:
    def __init__(self, url: str, token: str):
        self.url = url
        self.client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}"},
            timeout=50,
            trust_env=False,
        )

    async def answer(self, text: str) -> str:
        return await self._request({"action": "answer", "text": text})

    async def transcribe(self, audio: bytes) -> str:
        return await self._request({"action": "transcribe", "audio": b64encode(audio).decode("ascii")})

    async def _request(self, payload: dict[str, str]) -> str:
        response = await self.client.post(self.url, json=payload)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("result"), str):
            raise TypeError("Некорректный ответ ядра")
        return data["result"]

    async def aclose(self) -> None:
        await self.client.aclose()
