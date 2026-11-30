"""Прикладная логика ассистента."""

from datetime import datetime
from typing import Protocol
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Yakutsk")
WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


class AssistantBackend(Protocol):
    async def complete(self, system: str, text: str) -> str: ...

    async def transcribe(self, audio: bytes) -> str: ...


class AssistantService:
    def __init__(self, backend: AssistantBackend) -> None:
        self._backend = backend

    async def answer(self, text: str) -> str:
        now = datetime.now(TZ)
        system = (
            "Ты персональный ассистент в Telegram. Отвечай кратко и по-русски. "
            f"Сейчас {WEEKDAYS[now.weekday()]}, {now:%d.%m.%Y %H:%M} (часовой пояс Якутска)."
        )
        return await self._backend.complete(system, text)

    async def transcribe(self, audio: bytes) -> str:
        return await self._backend.transcribe(audio)
