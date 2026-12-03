"""Сессии, настройки и права пользователей Telegram."""

import asyncio
import json
import logging
import secrets
from dataclasses import asdict
from sqlite3 import Error as SQLiteError
from time import time

from openai.types.chat import ChatCompletionMessageParam

from .agent_protocol import ListKind, ListOperation, Progress, Stage
from .assistant import AssistantService, CalendarProposal
from .calendar_mcp import MCPError
from .repository import SQLiteRepository
from .list_service import LIST_NAMES, ListService, UserListTools

CONFIRMATION_TTL = 600
HISTORY_MESSAGES = 12
HISTORY_CHARS_PER_MESSAGE = 3_000
logger = logging.getLogger(__name__)


class TelegramAccessDenied(Exception):
    """Действие недоступно пользователю в этом чате."""


class ConversationService:
    def __init__(
        self,
        assistant: AssistantService,
        repository: SQLiteRepository,
        owner_id: int | None = None,
        *,
        admin_ids: frozenset[int] = frozenset(),
        user_locks: tuple[asyncio.Lock, ...] | None = None,
    ):
        self.assistant = assistant
        self.repository = repository
        self.lists = ListService(repository)
        self.owner_id = owner_id
        self.admin_ids = admin_ids
        self.user_locks = user_locks or tuple(asyncio.Lock() for _ in range(64))
        self.confirmation_prefix = secrets.token_urlsafe(9)

    def lock_for(self, user_id: int) -> asyncio.Lock:
        return self.user_locks[user_id % len(self.user_locks)]

    async def answer(
        self, text: str, user_id: int | None, chat_id: int | None, *, progress: Progress | None = None
    ) -> dict[str, str]:
        if user_id is None or chat_id != user_id:
            return {"result": await self.assistant.answer(text)}
        async with self.lock_for(user_id):
            return await self._answer_private(text, user_id, progress)

    async def answer_photo(
        self, image: bytes, mime_type: str, caption: str, user_id: int, chat_id: int, *,
        progress: Progress | None = None,
    ) -> dict[str, str]:
        if user_id != chat_id:
            raise TelegramAccessDenied("Распознавание фото доступно в личном чате с ботом.")
        async with self.lock_for(user_id):
            if progress is not None:
                progress(Stage.OCR)
            async with asyncio.timeout(32):
                recognized = await self.assistant.recognize_image(image, mime_type)
            if not recognized:
                return {"result": "На фото не удалось разобрать текст. Попробуй отправить более чёткий снимок."}
            # Подпись пользователя отделена от текста, извлечённого из изображения.
            text = json.dumps(
                {"подпись пользователя": caption, "OCR-текст фотографии": recognized},
                ensure_ascii=False,
            )
            if caption:
                return await self._answer_private(text, user_id, progress)
            result = f"Текст с фото:\n{recognized}"
            await self._save_exchange(user_id, text, result)
            return {"result": result}

    async def _answer_private(
        self, text: str, user_id: int, progress: Progress | None
    ) -> dict[str, str]:
        if progress is not None:
            progress(Stage.CONTEXT)
        stored = await asyncio.to_thread(self.repository.history, user_id, user_id, HISTORY_MESSAGES)
        history: list[ChatCompletionMessageParam] = [
            {"role": "user" if entry["role"] == "user" else "assistant",
             "content": entry["content"][:HISTORY_CHARS_PER_MESSAGE]}
            for entry in stored
        ]
        allow_calendar = user_id == self.owner_id
        result, proposal = await self.assistant.respond(
            text, lists=UserListTools(self.lists, user_id), allow_calendar=allow_calendar,
            history=history, progress=progress,
        )
        response = {"result": result}
        if proposal is not None and allow_calendar:
            confirmation_id = self.confirmation_prefix + secrets.token_urlsafe(18)
            now = time()
            await asyncio.to_thread(
                self.repository.store_confirmation,
                confirmation_id, user_id, user_id, proposal.name,
                proposal.arguments, now + CONFIRMATION_TTL, now,
            )
            response["confirmation_id"] = confirmation_id
        await self._save_exchange(user_id, text, result)
        return response

    async def _save_exchange(self, user_id: int, text: str, result: str) -> None:
        try:
            await asyncio.to_thread(
                self.repository.append_exchange, user_id, user_id, text, result, time()
            )
        except SQLiteError:
            logger.warning("Не удалось сохранить ответ в историю.")

    async def transcribe(self, audio: bytes) -> str:
        return await self.assistant.transcribe(audio)

    async def personal_list(
        self, kind: ListKind, user_id: int, chat_id: int, operation: ListOperation, *,
        page: int, title: str = "", item_id: int = 0,
    ) -> dict[str, object]:
        if user_id != chat_id:
            raise TelegramAccessDenied(f"{LIST_NAMES[kind]} доступен в личном чате с ботом.")
        async with self.lock_for(user_id):
            message = ""
            if operation != "list":
                change = await self.lists.change(kind, user_id, operation, title=title, item_id=item_id)
                message = change.message
            selection = await self.lists.list(kind, user_id, 1 if operation == "add" else page)
        return {"result": message, **asdict(selection)}

    async def user_settings(
        self, user_id: int, chat_id: int, show_transcript: bool | None = None
    ) -> dict[str, str | bool]:
        if user_id != chat_id:
            raise TelegramAccessDenied("Настройки доступны в личном чате с ботом.")
        async with self.lock_for(user_id):
            if show_transcript is None:
                show_transcript = await asyncio.to_thread(self.repository.show_transcript, user_id)
                result = "Настройки пользователя"
            else:
                await asyncio.to_thread(self.repository.set_show_transcript, user_id, show_transcript)
                result = "Настройки сохранены."
        return {
            "result": result,
            "show_transcript": show_transcript,
            "is_admin": user_id in self.admin_ids,
        }

    async def admin_status(self, user_id: int, chat_id: int) -> str:
        if user_id != chat_id or user_id not in self.admin_ids:
            raise TelegramAccessDenied("Доступ к администрированию ограничен.")
        status = await asyncio.to_thread(self.repository.status, time())
        return (
            "Администрирование\n"
            "База данных доступна.\n"
            f"Пользователи: {status['users']}\n"
            f"Сессии: {status['sessions']}\n"
            f"Сообщения: {status['messages']}\n"
            f"Ожидающие подтверждения: {status['pending_confirmations']}\n"
            f"Покупки: {status['shopping_items']}\n"
            f"Дела: {status['todo_items']}"
        )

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
        return "Твои настройки, сессии, история, списки и ожидающие подтверждения удалены."
