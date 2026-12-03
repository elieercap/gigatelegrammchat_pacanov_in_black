"""Клиент прикладных операций в процессе ядра."""

import json
from dataclasses import dataclass
from base64 import b64encode
from collections.abc import Awaitable, Callable
from typing import Literal, TypedDict, cast

import httpx

from .agent_protocol import (
    MAX_REPLY_LABEL, MAX_REPLY_OPTIONS, PROGRESS_MEDIA_TYPE, GoogleIntegration, ListKind, ListOperation, Stage,
)

CalendarDecision = Literal["confirm", "cancel"]
ShowProgress = Callable[[Stage], Awaitable[None]]


class ListItemView(TypedDict):
    id: int
    title: str
    done: bool


class ListView(TypedDict):
    result: str
    items: list[ListItemView]
    page: int
    pages: int


@dataclass(frozen=True)
class ReplyOptions:
    id: str
    options: list[str]


@dataclass(frozen=True)
class AgentReply:
    text: str
    confirmation_id: str | None = None
    reply_options: ReplyOptions | None = None


class CoreActionError(RuntimeError):
    """Ядро вернуло сообщение об ошибке выполнения."""


class CoreClient:
    def __init__(self, url: str, token: str):
        self.url = url
        self.client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}"},
            timeout=50,
            trust_env=False,
        )

    async def answer(self, text: str, user_id: int | None = None, chat_id: int | None = None) -> str:
        payload: dict[str, str | int] = {"action": "answer", "text": text}
        if user_id is not None and chat_id is not None:
            payload.update(user_id=user_id, chat_id=chat_id)
        result, _ = await self._request(payload)
        return result

    async def register(self, user_id: int, chat_id: int) -> None:
        await self._request({"action": "start", "user_id": user_id, "chat_id": chat_id})

    async def answer_for_user(
        self, text: str, user_id: int, chat_id: int, *, progress: ShowProgress
    ) -> AgentReply:
        return await self._stream_answer(
            {"action": "answer", "text": text, "user_id": user_id, "chat_id": chat_id}, progress
        )

    async def answer_photo(
        self, image: bytes, caption: str, user_id: int, chat_id: int, *, progress: ShowProgress
    ) -> AgentReply:
        return await self._stream_answer({
            "action": "photo", "image": b64encode(image).decode("ascii"), "caption": caption,
            "user_id": user_id, "chat_id": chat_id,
        }, progress)

    async def choose_reply(
        self, choice_id: str, option: int, user_id: int, chat_id: int, *, progress: ShowProgress
    ) -> AgentReply:
        return await self._stream_answer({
            "action": "reply_choice", "choice_id": choice_id, "option": option,
            "user_id": user_id, "chat_id": chat_id,
        }, progress)

    async def _stream_answer(
        self, payload: dict[str, str | int], progress: ShowProgress
    ) -> AgentReply:
        async with self.client.stream(
            "POST", self.url, json=payload, headers={"Accept": PROGRESS_MEDIA_TYPE}, timeout=85,
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                event = json.loads(line)
                if "stage" in event:
                    await progress(Stage(event["stage"]))
                    continue
                if event["status"] != 200:
                    raise CoreActionError(event["detail"])
                text, confirmation_id = self._read_answer(event)
                return AgentReply(text, confirmation_id, self._read_reply_options(event))
        raise CoreActionError("Ядро завершило соединение без ответа.")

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

    async def snooze_alarm(self, alarm_id: int, user_id: int, chat_id: int) -> str:
        result, _ = await self._request({
            "action": "snooze_alarm", "alarm_id": alarm_id, "user_id": user_id, "chat_id": chat_id,
        })
        return result

    async def postpone_event(self, token: str, user_id: int, chat_id: int) -> AgentReply:
        result, confirmation_id = await self._request({
            "action": "postpone_event", "token": token, "user_id": user_id, "chat_id": chat_id,
        })
        return AgentReply(result, confirmation_id)

    async def digest(self, user_id: int, chat_id: int, enabled: bool | None = None) -> tuple[str, bool]:
        payload: dict[str, str | int | bool] = {"action": "digest", "user_id": user_id, "chat_id": chat_id}
        if enabled is not None:
            payload["enabled"] = enabled
        data = await self._request_data(payload)
        if not isinstance(data.get("digest_enabled"), bool):
            raise TypeError("Некорректный ответ ядра")
        return str(data["result"]), bool(data["digest_enabled"])

    async def begin_google(
        self, user_id: int, chat_id: int, integration: GoogleIntegration, bot_username: str,
    ) -> tuple[str, str | None]:
        data = await self._request_data({
            "action": "begin_google", "user_id": user_id, "chat_id": chat_id,
            "integration": integration, "bot_username": bot_username,
        })
        url = data.get("url")
        return str(data["result"]), url if isinstance(url, str) else None

    async def confirm_google(self, user_id: int, chat_id: int, integration: GoogleIntegration, receipt: str) -> str:
        result, _ = await self._request({
            "action": "confirm_google", "user_id": user_id, "chat_id": chat_id,
            "integration": integration, "receipt": receipt,
        })
        return result

    async def transcribe(self, audio: bytes, user_id: int | None = None) -> str:
        payload: dict[str, str | int] = {"action": "transcribe", "audio": b64encode(audio).decode("ascii")}
        if user_id is not None:
            payload["user_id"] = user_id
        try:
            result, _ = await self._request(payload)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 422:
                raise CoreActionError(exc.response.json()["detail"]) from exc
            raise
        return result

    async def reset_context(self, user_id: int, chat_id: int) -> str:
        result, _ = await self._request(
            {"action": "reset_context", "user_id": user_id, "chat_id": chat_id}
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

    async def unread_mail(self, user_id: int, chat_id: int, limit: int, *, important: bool = False) -> str:
        try:
            result, _ = await self._request({
                "action": "unread_mail", "user_id": user_id, "chat_id": chat_id, "limit": limit,
                "important": important,
            })
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (403, 502, 503, 504):
                raise CoreActionError(exc.response.json()["detail"]) from exc
            raise
        return result

    async def personal_list(
        self,
        kind: ListKind,
        operation: ListOperation,
        user_id: int,
        chat_id: int,
        *,
        page: int = 1,
        title: str | None = None,
        item_id: int | None = None,
    ) -> ListView:
        payload: dict[str, str | int] = {
            "action": kind, "operation": operation,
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
        return cast(ListView, data)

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

    async def _request(self, payload: dict[str, str | int | bool]) -> tuple[str, str | None]:
        return self._read_answer(await self._request_data(payload))

    @staticmethod
    def _read_answer(data: dict[str, object]) -> tuple[str, str | None]:
        result = data.get("result")
        confirmation_id = data.get("confirmation_id")
        if not isinstance(result, str) or (confirmation_id is not None and not isinstance(confirmation_id, str)):
            raise TypeError("Некорректный ответ ядра")
        return result, confirmation_id

    @staticmethod
    def _read_reply_options(data: dict[str, object]) -> ReplyOptions | None:
        buttons = data.get("reply_buttons")
        if buttons is None:
            return None
        if not isinstance(buttons, dict):
            raise TypeError("Некорректный ответ ядра")
        choice_id, options = buttons.get("id"), buttons.get("options")
        if (not isinstance(choice_id, str) or len(choice_id) != 36
                or not isinstance(options, list) or not 2 <= len(options) <= MAX_REPLY_OPTIONS
                or any(not isinstance(label, str) or not 1 <= len(label) <= MAX_REPLY_LABEL for label in options)):
            raise TypeError("Некорректные варианты ответа")
        return ReplyOptions(choice_id, options)

    async def aclose(self) -> None:
        await self.client.aclose()
