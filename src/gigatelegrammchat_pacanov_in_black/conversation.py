"""Сессии Telegram и подтверждение операций календаря."""

import asyncio
import logging
import secrets
from sqlite3 import Error as SQLiteError
from time import time

from .assistant import AssistantService, CalendarProposal
from .calendar_mcp import MCPError
from .repository import SQLiteRepository

CONFIRMATION_TTL = 600
logger = logging.getLogger(__name__)


class ConversationService:
    def __init__(
        self,
        assistant: AssistantService,
        repository: SQLiteRepository,
        owner_id: int | None = None,
        *,
        user_locks: tuple[asyncio.Lock, ...] | None = None,
    ):
        self.assistant = assistant
        self.repository = repository
        self.owner_id = owner_id
        self.user_locks = user_locks or tuple(asyncio.Lock() for _ in range(64))
        self.confirmation_prefix = secrets.token_urlsafe(9)

    def lock_for(self, user_id: int) -> asyncio.Lock:
        return self.user_locks[user_id % len(self.user_locks)]

    async def answer(
        self, text: str, user_id: int | None, chat_id: int | None
    ) -> dict[str, str]:
        if user_id is None or chat_id != user_id:
            return {"result": await self.assistant.answer(text)}
        async with self.lock_for(user_id):
            confirmation_id = None
            if user_id == self.owner_id:
                result, proposal = await self.assistant.propose(text)
                if proposal is not None:
                    confirmation_id = self.confirmation_prefix + secrets.token_urlsafe(18)
                    now = time()
                    await asyncio.to_thread(
                        self.repository.store_confirmation,
                        confirmation_id, user_id, chat_id, proposal.name,
                        proposal.arguments, now + CONFIRMATION_TTL, now,
                    )
            else:
                result = await self.assistant.answer(text)
            await asyncio.to_thread(
                self.repository.append_exchange, user_id, chat_id, text, result, time()
            )
            response = {"result": result}
            if confirmation_id is not None:
                response["confirmation_id"] = confirmation_id
            return response

    async def transcribe(self, audio: bytes) -> str:
        return await self.assistant.transcribe(audio)

    async def resolve(
        self, action: str, confirmation_id: str, user_id: int, chat_id: int
    ) -> str:
        unavailable = "Подтверждение недоступно или уже обработано."
        if user_id != self.owner_id or user_id != chat_id:
            return unavailable
        if not confirmation_id.startswith(self.confirmation_prefix):
            return unavailable
        async with self.lock_for(user_id):
            pending = await asyncio.to_thread(
                self.repository.take_confirmation, confirmation_id, user_id, chat_id, time()
            )
            if pending is None:
                return unavailable
            if action == "cancel":
                result = "Изменение отменено."
                user_message = "Отменить изменение календаря"
            else:
                user_message = "Подтвердить изменение календаря"
                try:
                    async with asyncio.timeout(35):
                        result = await self.assistant.execute(CalendarProposal(*pending))
                except (MCPError, TimeoutError):
                    logger.warning("Не удалось подтвердить результат изменения календаря.")
                    result = "Результат не подтверждён. Проверьте календарь перед повтором."
            try:
                await asyncio.to_thread(
                    self.repository.append_exchange, user_id, chat_id, user_message, result, time()
                )
            except SQLiteError:
                logger.warning("Не удалось сохранить результат изменения календаря в историю.")
            return result

    async def delete_data(self, user_id: int, chat_id: int) -> str:
        if user_id != chat_id:
            return "Удалить данные можно в личном чате с ботом."
        async with self.lock_for(user_id):
            await asyncio.to_thread(self.repository.delete_user, user_id)
        return "Твои сессии, история, списки и ожидающие подтверждения удалены."
