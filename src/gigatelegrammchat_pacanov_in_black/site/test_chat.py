"""Тестовые разговоры в админке со своим зашифрованным хранилищем."""

import asyncio
import logging
from collections.abc import Callable
from sqlite3 import Error as SQLiteError
from time import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ..agent_protocol import MAX_REPLY_OPTIONS
from ..assistant_router import AnswerRequest, ReplyChoiceRequest, perform_action
from ..conversation import ConversationService
from ..repository import SQLiteRepository
from ..usage import track_activity

logger = logging.getLogger(__name__)
__test__ = False
ChatId = Annotated[int, Path(gt=0, le=9_007_199_254_740_991)]
MessageText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=65_536)]


class TestChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: MessageText


class TestChatChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    choice_id: str = Field(pattern=r"^[A-Za-z0-9_-]{36}$")
    option: int = Field(ge=0, lt=MAX_REPLY_OPTIONS, strict=True)


class AdminChatRepository(SQLiteRepository):
    def initialize(self) -> None:
        super().initialize()
        with self._connection() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS admin_chats (
                    id INTEGER PRIMARY KEY AUTOINCREMENT
                );
                CREATE TABLE IF NOT EXISTS admin_transcript (
                    id INTEGER PRIMARY KEY,
                    chat_id INTEGER NOT NULL REFERENCES admin_chats(id) ON DELETE CASCADE,
                    choice_id TEXT,
                    payload BLOB NOT NULL
                );
                CREATE INDEX IF NOT EXISTS admin_transcript_chat_id
                    ON admin_transcript(chat_id, id);
                CREATE UNIQUE INDEX IF NOT EXISTS admin_transcript_choice_id
                    ON admin_transcript(choice_id) WHERE choice_id IS NOT NULL;
            """)

    def list_chats(self) -> list[int]:
        with self._connection() as connection:
            return [row[0] for row in connection.execute("SELECT id FROM admin_chats ORDER BY id DESC")]

    def create_chat(self) -> int:
        with self._connection() as connection:
            (chat_id,) = connection.execute("INSERT INTO admin_chats DEFAULT VALUES RETURNING id").fetchone()
        return chat_id

    def require_chat(self, chat_id: int) -> None:
        with self._connection() as connection:
            row = connection.execute("SELECT 1 FROM admin_chats WHERE id = ?", (chat_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Чат не найден.")

    def transcript(self, chat_id: int) -> list[dict]:
        self.require_chat(chat_id)
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT pending.confirmation_id, transcript.payload
                FROM admin_transcript AS transcript
                LEFT JOIN pending_confirmations AS pending
                    ON pending.confirmation_id = transcript.choice_id AND pending.expires_at > ?
                WHERE transcript.chat_id = ? ORDER BY transcript.id
                """,
                (time(), chat_id),
            ).fetchall()
        turns = []
        for choice_id, payload in rows:
            turn = self._decrypt(payload)
            if choice_id is None:
                turn.pop("reply_buttons", None)
            turns.append(turn)
        return turns

    def selected_reply(self, chat_id: int, choice_id: str, option: int) -> str:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT transcript.payload FROM admin_transcript AS transcript
                JOIN pending_confirmations AS pending ON pending.confirmation_id = transcript.choice_id
                WHERE transcript.chat_id = ? AND transcript.choice_id = ? AND pending.expires_at > ?
                """,
                (chat_id, choice_id, time()),
            ).fetchone()
        if row is not None:
            options = self._decrypt(row[0])["reply_buttons"]["options"]
            if 0 <= option < len(options):
                return options[option]
        raise HTTPException(409, "Кнопка больше недоступна.")

    def append_turn(self, chat_id: int, turn: dict, consumed_choice: str | None) -> None:
        buttons = turn.get("reply_buttons")
        with self._connection() as connection:
            if consumed_choice is not None:
                connection.execute(
                    "UPDATE admin_transcript SET choice_id = NULL WHERE chat_id = ? AND choice_id = ?",
                    (chat_id, consumed_choice),
                )
            connection.execute(
                "INSERT INTO admin_transcript (chat_id, choice_id, payload) VALUES (?, ?, ?)",
                (chat_id, buttons["id"] if buttons else None, self._encrypt(turn)),
            )

    def delete_chat(self, chat_id: int) -> None:
        with self._connection() as connection:
            deleted = connection.execute("DELETE FROM admin_chats WHERE id = ?", (chat_id,)).rowcount
            if deleted == 0:
                raise HTTPException(404, "Чат не найден.")
            connection.execute("DELETE FROM users WHERE id = ?", (self._user_scope(chat_id),))


class TestChats:
    def __init__(
        self, repository: SQLiteRepository, get_conversation: Callable[[], ConversationService | None],
    ) -> None:
        self.usage_repository = repository
        self.repository = AdminChatRepository(repository.path.with_name(f"{repository.path.name}.admin-tests.sqlite3"))
        self.get_conversation = get_conversation
        self.locks = tuple(asyncio.Lock() for _ in range(32))

    def initialize(self) -> None:
        self.repository.initialize()

    def purge_expired_data(self, now: float) -> None:
        self.repository.purge_expired_data(now)

    def lock_for(self, chat_id: int) -> asyncio.Lock:
        return self.locks[chat_id % len(self.locks)]

    async def db[T](self, operation: Callable[..., T], *args: object) -> T:
        try:
            return await asyncio.to_thread(operation, *args)
        except SQLiteError:
            logger.warning("Хранилище тестовых чатов недоступно.")
            raise HTTPException(503, "Хранилище тестовых чатов недоступно.") from None

    async def send(self, chat_id: int, payload: AnswerRequest | ReplyChoiceRequest) -> dict:
        async with self.lock_for(chat_id):
            await self.db(self.repository.require_chat, chat_id)
            async with track_activity(self.usage_repository, "admin_test", payload.action, None):
                current = self.get_conversation()
                if current is None:
                    raise HTTPException(503, "Настройте провайдера модели.")
                # Админка использует текущую модель, а списки и память принадлежат тестовому чату.
                conversation = ConversationService(current.assistant, self.repository)
                choice_id = None
                if isinstance(payload, ReplyChoiceRequest):
                    choice_id = payload.choice_id
                    text = await self.db(self.repository.selected_reply, chat_id, choice_id, payload.option)
                else:
                    text = payload.text
                response = await perform_action(payload, conversation)
                turn = {"user": text, "assistant": response["result"]}
                if "reply_buttons" in response:
                    turn["reply_buttons"] = response["reply_buttons"]
                await self.db(self.repository.append_turn, chat_id, turn, choice_id)
            return turn


def create_test_chat_router(
    chats: TestChats, check_admin_request: Callable[[Request], None],
) -> APIRouter:
    router = APIRouter(prefix="/api/test-chats")
    write = [Depends(check_admin_request)]

    @router.get("")
    async def list_chats() -> dict:
        return {"chats": await chats.db(chats.repository.list_chats)}

    @router.post("", dependencies=write, status_code=201)
    async def create_chat() -> dict:
        return {"id": await chats.db(chats.repository.create_chat)}

    @router.get("/{chat_id}")
    async def get_chat(chat_id: ChatId) -> dict:
        async with chats.lock_for(chat_id):
            return {"turns": await chats.db(chats.repository.transcript, chat_id)}

    @router.post("/{chat_id}/messages", dependencies=write)
    async def send_message(chat_id: ChatId, payload: TestChatMessage) -> dict:
        request = AnswerRequest(action="answer", text=payload.text, user_id=chat_id, chat_id=chat_id)
        return await chats.send(chat_id, request)

    @router.post("/{chat_id}/choices", dependencies=write)
    async def choose_reply(chat_id: ChatId, payload: TestChatChoice) -> dict:
        request = ReplyChoiceRequest(
            action="reply_choice", user_id=chat_id, chat_id=chat_id,
            choice_id=payload.choice_id, option=payload.option,
        )
        return await chats.send(chat_id, request)

    @router.delete("/{chat_id}", dependencies=write, status_code=204)
    async def delete_chat(chat_id: ChatId) -> None:
        async with chats.lock_for(chat_id):
            await chats.db(chats.repository.delete_chat, chat_id)

    return router
