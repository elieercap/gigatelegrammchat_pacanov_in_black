"""Внутренние эндпоинты Telegram-воркера."""

import asyncio
import base64
import logging
import secrets
from collections.abc import Callable
from sqlite3 import Error as SQLiteError
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from openai import APIError, APITimeoutError
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from .conversation import ConversationService, TelegramAccessDenied
from .todo_service import MAX_TODO_ID, MAX_TODO_PAGE, MAX_TODO_TITLE, TodoInputError, TodoOperation

logger = logging.getLogger(__name__)
ASSISTANT_PATH = "/api/assistant"
MAX_AUDIO_SIZE = 20 * 1024 * 1024
MAX_ENCODED_AUDIO_SIZE = 4 * ((MAX_AUDIO_SIZE + 2) // 3)
MAX_BODY_SIZE = MAX_ENCODED_AUDIO_SIZE + 1024


class AnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["answer"]
    text: str = Field(min_length=1, max_length=65_536)
    user_id: int | None = Field(default=None, gt=0, strict=True)
    chat_id: int | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def validate_identity(self) -> "AnswerRequest":
        if (self.user_id is None) != (self.chat_id is None) or self.chat_id == 0:
            raise ValueError("Укажите пользователя и чат вместе.")
        return self


class TranscribeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["transcribe"]
    audio: str = Field(min_length=1, max_length=MAX_ENCODED_AUDIO_SIZE)


class UserRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: int = Field(gt=0, strict=True)
    chat_id: int = Field(strict=True)


class ConfirmationRequest(UserRequest):
    action: Literal["confirm", "cancel"]
    confirmation_id: str = Field(pattern=r"^[A-Za-z0-9_-]{36}$")


class DeleteDataRequest(UserRequest):
    action: Literal["delete_data"]


class GetSettingsRequest(UserRequest):
    action: Literal["settings"]


class SetSettingsRequest(UserRequest):
    action: Literal["set_settings"]
    show_transcript: bool = Field(strict=True)


class AdminStatusRequest(UserRequest):
    action: Literal["admin_status"]


class TodoRequest(UserRequest):
    action: Literal["todo"]
    operation: TodoOperation
    page: int = Field(default=1, ge=1, le=MAX_TODO_PAGE, strict=True)
    title: str | None = Field(default=None, min_length=1, max_length=MAX_TODO_TITLE)
    item_id: int | None = Field(default=None, gt=0, le=MAX_TODO_ID, strict=True)

    @model_validator(mode="after")
    def validate_operation(self) -> "TodoRequest":
        if (self.operation == "add") != (self.title is not None):
            raise ValueError("Укажите название только при добавлении задачи.")
        if (self.operation in ("complete", "reopen", "delete")) != (self.item_id is not None):
            raise ValueError("Укажите номер задачи для этого действия.")
        return self


AssistantRequest = TypeAdapter(Annotated[
    AnswerRequest | TranscribeRequest | ConfirmationRequest | DeleteDataRequest
    | GetSettingsRequest | SetSettingsRequest | AdminStatusRequest | TodoRequest,
    Field(discriminator="action"),
])


async def parse_request(request: Request):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_SIZE:
            raise HTTPException(413, "Запрос слишком большой.")
        body.extend(chunk)
    try:
        return AssistantRequest.validate_json(body)
    except ValidationError:
        raise HTTPException(422, "Проверьте формат запроса к ассистенту.") from None


def decode_audio(encoded: str) -> bytes:
    try:
        audio = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise HTTPException(422, "Проверьте кодировку аудио.") from None
    if not 0 < len(audio) <= MAX_AUDIO_SIZE:
        raise HTTPException(413, "Недопустимый размер аудио.")
    return audio


def create_assistant_router(
    token: str,
    get_conversation: Callable[[], ConversationService | None],
) -> APIRouter:
    router = APIRouter()
    expected_token = f"Bearer {token}".encode()

    @router.post(ASSISTANT_PATH)
    async def assistant_action(request: Request) -> dict[str, object]:
        authorization = request.headers.get("Authorization", "").encode()
        if not secrets.compare_digest(authorization, expected_token):
            raise HTTPException(401, "Требуется доступ к ядру.", headers={"WWW-Authenticate": "Bearer"})
        payload = await parse_request(request)
        service = get_conversation()
        if service is None:
            raise HTTPException(503, "Настройте провайдера модели.")

        try:
            async with asyncio.timeout(45):
                if isinstance(payload, AnswerRequest):
                    return await service.answer(payload.text, payload.user_id, payload.chat_id)
                if isinstance(payload, ConfirmationRequest):
                    result = await service.resolve(
                        payload.action, payload.confirmation_id, payload.user_id, payload.chat_id
                    )
                elif isinstance(payload, DeleteDataRequest):
                    result = await service.delete_data(payload.user_id, payload.chat_id)
                elif isinstance(payload, (GetSettingsRequest, SetSettingsRequest)):
                    show_transcript = payload.show_transcript if isinstance(payload, SetSettingsRequest) else None
                    return await service.user_settings(payload.user_id, payload.chat_id, show_transcript)
                elif isinstance(payload, AdminStatusRequest):
                    result = await service.admin_status(payload.user_id, payload.chat_id)
                elif isinstance(payload, TodoRequest):
                    return await service.todo(
                        payload.user_id, payload.chat_id, payload.operation,
                        page=payload.page, title=payload.title or "", item_id=payload.item_id or 0,
                    )
                else:
                    result = await service.transcribe(decode_audio(payload.audio))
        except TelegramAccessDenied as exc:
            raise HTTPException(403, str(exc)) from None
        except TodoInputError as exc:
            raise HTTPException(422, str(exc)) from None
        except (APITimeoutError, TimeoutError):
            logger.warning("Ассистент не ответил вовремя.")
            raise HTTPException(504, "Ассистент не ответил вовремя.") from None
        except APIError as exc:
            logger.warning("Ошибка провайдера модели: %s", type(exc).__name__)
            raise HTTPException(502, "Провайдер модели недоступен.") from None
        except SQLiteError:
            logger.warning("База данных ассистента недоступна.")
            raise HTTPException(503, "База данных ассистента недоступна.") from None
        return {"result": result}

    return router
