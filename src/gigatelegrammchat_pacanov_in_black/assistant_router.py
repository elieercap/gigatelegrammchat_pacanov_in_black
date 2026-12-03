"""Внутренние эндпоинты Telegram-воркера."""

import asyncio
import base64
import json
import logging
import secrets
from collections.abc import AsyncIterator, Callable
from sqlite3 import Error as SQLiteError
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from openai import APIError, APITimeoutError
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from .agent_protocol import (
    GOOGLE_RECEIPT_PATTERN, MAX_IMAGE_SIZE, MAX_ITEM_ID, MAX_ITEM_TITLE, MAX_LIST_PAGE, MAX_REPLY_OPTIONS,
    PROGRESS_MEDIA_TYPE, TOKEN_PATTERN, GoogleIntegration, ListOperation, Progress, Stage,
)
from .backends import IncompleteTranscription, OCRUnavailable
from .conversation import ConversationService, TelegramAccessDenied
from .google_oauth import BOT_USERNAME_PATTERN
from .list_service import ListInputError
from .mail_tools import DEFAULT_LIMIT, MAX_LIMIT
from .usage import track_activity

logger = logging.getLogger(__name__)
ASSISTANT_PATH = "/api/assistant"
MAX_AUDIO_SIZE = 20 * 1024 * 1024
MAX_ENCODED_AUDIO_SIZE = 4 * ((MAX_AUDIO_SIZE + 2) // 3)
MAX_ENCODED_IMAGE_SIZE = 4 * ((MAX_IMAGE_SIZE + 2) // 3)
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
    user_id: int | None = Field(default=None, gt=0, strict=True)


class UserRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: int = Field(gt=0, strict=True)
    chat_id: int = Field(strict=True)


class RegisterRequest(UserRequest):
    action: Literal["start"]


class PhotoRequest(UserRequest):
    action: Literal["photo"]
    image: str = Field(min_length=1, max_length=MAX_ENCODED_IMAGE_SIZE)
    caption: str = Field(default="", max_length=4096)


class ReplyChoiceRequest(UserRequest):
    action: Literal["reply_choice"]
    choice_id: str = Field(pattern=r"^[A-Za-z0-9_-]{36}$")
    option: int = Field(ge=0, lt=MAX_REPLY_OPTIONS, strict=True)


class ConfirmationRequest(UserRequest):
    action: Literal["confirm", "cancel"]
    confirmation_id: str = Field(pattern=r"^[A-Za-z0-9_-]{36}$")


class ResetContextRequest(UserRequest):
    action: Literal["reset_context"]


class DeleteDataRequest(UserRequest):
    action: Literal["delete_data"]


class GetSettingsRequest(UserRequest):
    action: Literal["settings"]


class SetSettingsRequest(UserRequest):
    action: Literal["set_settings"]
    show_transcript: bool = Field(strict=True)


class AdminStatusRequest(UserRequest):
    action: Literal["admin_status"]


class MailRequest(UserRequest):
    action: Literal["unread_mail"]
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, strict=True)
    important: bool = Field(default=False, strict=True)


class GoogleBeginRequest(UserRequest):
    action: Literal["begin_google"]
    integration: GoogleIntegration
    bot_username: str = Field(pattern=BOT_USERNAME_PATTERN)


class GoogleConfirmRequest(UserRequest):
    action: Literal["confirm_google"]
    integration: GoogleIntegration
    receipt: str = Field(pattern=GOOGLE_RECEIPT_PATTERN)


class SnoozeRequest(UserRequest):
    action: Literal["snooze_alarm"]
    alarm_id: int = Field(gt=0, le=MAX_ITEM_ID, strict=True)


class PostponeRequest(UserRequest):
    action: Literal["postpone_event"]
    token: str = Field(pattern=TOKEN_PATTERN)


class DigestRequest(UserRequest):
    action: Literal["digest"]
    enabled: bool | None = Field(default=None, strict=True)


class ListRequest(UserRequest):
    action: Literal["todo", "shopping"]
    operation: ListOperation
    page: int = Field(default=1, ge=1, le=MAX_LIST_PAGE, strict=True)
    title: str | None = Field(default=None, min_length=1, max_length=MAX_ITEM_TITLE)
    item_id: int | None = Field(default=None, gt=0, le=MAX_ITEM_ID, strict=True)

    @model_validator(mode="after")
    def validate_operation(self) -> "ListRequest":
        if (self.operation == "add") != (self.title is not None):
            raise ValueError("Укажите название только при добавлении позиции.")
        if (self.operation in ("complete", "reopen", "delete")) != (self.item_id is not None):
            raise ValueError("Укажите номер позиции для этого действия.")
        return self


Action = (
    AnswerRequest | PhotoRequest | TranscribeRequest | ConfirmationRequest | DeleteDataRequest
    | GetSettingsRequest | SetSettingsRequest | AdminStatusRequest | ListRequest | ReplyChoiceRequest
    | ResetContextRequest | RegisterRequest | MailRequest | SnoozeRequest | PostponeRequest | DigestRequest
    | GoogleBeginRequest | GoogleConfirmRequest
)
AgentRequest = AnswerRequest | PhotoRequest | ReplyChoiceRequest
AssistantRequest = TypeAdapter(Annotated[Action, Field(discriminator="action")])


async def parse_request(request: Request) -> Action:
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


def decode_photo(encoded: str) -> tuple[bytes, str]:
    try:
        image = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise HTTPException(422, "Проверьте кодировку фотографии.") from None
    if not 0 < len(image) <= MAX_IMAGE_SIZE:
        raise HTTPException(413, "Недопустимый размер фотографии.")
    if image.startswith(b"\xff\xd8\xff"):
        return image, "image/jpeg"
    if image.startswith(b"\x89PNG\r\n\x1a\n"):
        return image, "image/png"
    if image.startswith(b"RIFF") and image[8:12] == b"WEBP":
        return image, "image/webp"
    raise HTTPException(422, "Поддерживаются фотографии в JPEG, PNG и WebP.")


async def perform_action(
    payload: Action, service: ConversationService, progress: Progress | None = None
) -> dict[str, object]:
    user_id = None if isinstance(payload, DeleteDataRequest) else getattr(payload, "user_id", None)
    action = f"{payload.action}.{payload.operation}" if isinstance(payload, ListRequest) else payload.action
    async with track_activity(service.repository, "telegram", action, user_id):
        return await _perform_action(payload, service, progress)


async def _perform_action(
    payload: Action, service: ConversationService, progress: Progress | None
) -> dict[str, object]:
    try:
        async with asyncio.timeout(78 if isinstance(payload, AgentRequest) else 45):
            if isinstance(payload, RegisterRequest):
                return {"result": ""}
            if isinstance(payload, AnswerRequest):
                return await service.answer(
                    payload.text, payload.user_id, payload.chat_id, progress=progress
                )
            if isinstance(payload, PhotoRequest):
                image, mime_type = decode_photo(payload.image)
                return await service.answer_photo(
                    image, mime_type, payload.caption.strip(), payload.user_id, payload.chat_id,
                    progress=progress,
                )
            if isinstance(payload, ReplyChoiceRequest):
                return await service.choose_reply(
                    payload.choice_id, payload.option, payload.user_id, payload.chat_id, progress=progress
                )
            if isinstance(payload, ConfirmationRequest):
                result = await service.resolve(
                    payload.action, payload.confirmation_id, payload.user_id, payload.chat_id
                )
            elif isinstance(payload, ResetContextRequest):
                result = await service.reset_context(payload.user_id, payload.chat_id)
            elif isinstance(payload, DeleteDataRequest):
                result = await service.delete_data(payload.user_id, payload.chat_id)
            elif isinstance(payload, (GetSettingsRequest, SetSettingsRequest)):
                show_transcript = payload.show_transcript if isinstance(payload, SetSettingsRequest) else None
                return await service.user_settings(payload.user_id, payload.chat_id, show_transcript)
            elif isinstance(payload, AdminStatusRequest):
                result = await service.admin_status(payload.user_id, payload.chat_id)
            elif isinstance(payload, MailRequest):
                result = await service.unread_mail(
                    payload.user_id, payload.chat_id, payload.limit, important=payload.important,
                )
            elif isinstance(payload, GoogleBeginRequest):
                return await service.begin_google(payload.user_id, payload.chat_id, payload.integration, payload.bot_username)
            elif isinstance(payload, GoogleConfirmRequest):
                result = await service.confirm_google(payload.user_id, payload.chat_id, payload.integration, payload.receipt)
            elif isinstance(payload, SnoozeRequest):
                result = await service.snooze_alarm(payload.user_id, payload.chat_id, payload.alarm_id)
            elif isinstance(payload, PostponeRequest):
                return await service.postpone_event(payload.token, payload.user_id, payload.chat_id)
            elif isinstance(payload, DigestRequest):
                return await service.digest(payload.user_id, payload.chat_id, payload.enabled)
            elif isinstance(payload, ListRequest):
                return await service.personal_list(
                    payload.action, payload.user_id, payload.chat_id, payload.operation,
                    page=payload.page, title=payload.title or "", item_id=payload.item_id or 0,
                )
            else:
                result = await service.transcribe(decode_audio(payload.audio))
    except TelegramAccessDenied as exc:
        raise HTTPException(403, str(exc)) from None
    except (ListInputError, OCRUnavailable, IncompleteTranscription) as exc:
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


async def stream_answer(
    payload: AgentRequest, service: ConversationService
) -> AsyncIterator[str]:
    events: asyncio.Queue[dict[str, object]] = asyncio.Queue()

    def progress(stage: Stage) -> None:
        events.put_nowait({"stage": stage})

    async def run() -> None:
        try:
            result = await perform_action(payload, service, progress)
        except HTTPException as exc:
            events.put_nowait({"status": exc.status_code, "detail": exc.detail})
        except Exception as exc:
            logger.error("Сбой при выполнении запроса ассистента: %s", type(exc).__name__)
            events.put_nowait({"status": 500, "detail": "Не удалось обработать запрос."})
        else:
            events.put_nowait({"status": 200, **result})

    task = asyncio.create_task(run())
    try:
        while True:
            event = await events.get()
            yield json.dumps(event, ensure_ascii=False) + "\n"
            if "status" in event:
                return
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def create_assistant_router(
    token: str,
    get_conversation: Callable[[], ConversationService | None],
) -> APIRouter:
    router = APIRouter()
    expected_token = f"Bearer {token}".encode()

    @router.post(ASSISTANT_PATH, response_model=None)
    async def assistant_action(request: Request) -> dict[str, object] | StreamingResponse:
        authorization = request.headers.get("Authorization", "").encode()
        if not secrets.compare_digest(authorization, expected_token):
            raise HTTPException(401, "Требуется доступ к ядру.", headers={"WWW-Authenticate": "Bearer"})
        payload = await parse_request(request)
        service = get_conversation()
        if service is None:
            raise HTTPException(503, "Настройте провайдера модели.")
        if (isinstance(payload, AgentRequest)
                and request.headers.get("Accept") == PROGRESS_MEDIA_TYPE):
            return StreamingResponse(stream_answer(payload, service), media_type=PROGRESS_MEDIA_TYPE)
        return await perform_action(payload, service)

    return router
