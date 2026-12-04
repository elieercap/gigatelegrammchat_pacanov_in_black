"""Telegram Mini App «Мой день»: страница и API для неё.

Страница открывается кнопкой меню бота. Каждый запрос к API несёт строку
``Telegram.WebApp.initData`` в заголовке ``X-Telegram-Init-Data``; ядро проверяет её
подпись токеном бота (HMAC-SHA256 по алгоритму Telegram) и срок действия, поэтому
пользователь не может выдать себя за другого. Данные те же, что видит агент:
события календарей и непрочитанная почта (только с доступом к ним), дела, покупки
и будильники.
"""

import asyncio
import hashlib
import hmac
import json
import logging
from collections.abc import Callable
from pathlib import Path
from time import time
from typing import Annotated, Literal
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, Header, HTTPException, Path as PathParam
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .agent_protocol import MAX_ITEM_TITLE
from .alarms import AlarmStore, Alarm
from .conversation import ConversationService
from .list_service import ListInputError

STATIC_DIR = Path(__file__).with_name("miniapp_static")
STATIC_FILES = {"app.js": "text/javascript", "app.css": "text/css"}
INIT_DATA_MAX_AGE = 24 * 3600
LIST_LIMIT = 100
CALENDAR_TIMEOUT = 10
MAIL_LIMIT = 5
MAIL_TIMEOUT = 15
SNIPPET_LIMIT = 140
PATH_PREFIXES = ("/app/", "/api/webapp/")
CSP = (
    "default-src 'self'; script-src 'self' https://telegram.org; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'; "
    "frame-ancestors https://web.telegram.org https://*.telegram.org"
)
logger = logging.getLogger(__name__)

ListKindParam = Literal["todo", "shopping"]
Period = Literal["today", "tomorrow", "week"]


def is_miniapp_path(path: str) -> bool:
    return path == "/app" or path.startswith(PATH_PREFIXES)


def verify_init_data(
    init_data: str, bot_token: str, *, now: float | None = None, max_age: int = INIT_DATA_MAX_AGE,
) -> dict | None:
    """Возвращает пользователя из initData или None, если подпись или срок неверны."""
    if not init_data or not bot_token:
        return None
    try:
        fields = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    received = fields.pop("hash", "")
    check_string = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        return None
    try:
        auth_date = int(fields.get("auth_date", "0"))
        user = json.loads(fields.get("user", ""))
    except ValueError:
        return None
    if (now if now is not None else time()) - auth_date > max_age:
        return None
    if not isinstance(user, dict) or not isinstance(user.get("id"), int) or user["id"] <= 0:
        return None
    return user


class StateRequest(BaseModel):
    period: Period = "today"


class ItemUpdate(BaseModel):
    done: bool


class ItemCreate(BaseModel):
    title: str = Field(min_length=1, max_length=MAX_ITEM_TITLE)


def create_miniapp_router(
    telegram_token: Callable[[], str],
    conversation: Callable[[], ConversationService | None],
    alarms: AlarmStore,
) -> APIRouter:
    router = APIRouter()

    def current_user(
        init_data: Annotated[str, Header(alias="X-Telegram-Init-Data", max_length=8192)] = "",
    ) -> int:
        user = verify_init_data(init_data, telegram_token())
        if user is None:
            raise HTTPException(401, "Откройте приложение из Telegram.")
        return int(user["id"])

    def service() -> ConversationService:
        current = conversation()
        if current is None:
            raise HTTPException(503, "Ассистент ещё запускается. Попробуйте через минуту.")
        return current

    User = Annotated[int, Depends(current_user)]
    Service = Annotated[ConversationService, Depends(service)]

    @router.get("/app", include_in_schema=False)
    async def page() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html")

    @router.get("/app/{name}", include_in_schema=False)
    async def asset(name: str) -> FileResponse:
        if name not in STATIC_FILES:
            raise HTTPException(404)
        return FileResponse(STATIC_DIR / name, media_type=STATIC_FILES[name])

    async def items(current: ConversationService, kind: str, user_id: int) -> list[dict]:
        rows, _count = await asyncio.to_thread(
            current.lists.repository.list_items, kind, user_id, LIST_LIMIT, 0, ""
        )
        return [{"id": item.id, "title": item.title, "done": item.done} for item in rows]

    async def alarm_list(user_id: int) -> list[dict]:
        found: list[Alarm] = await asyncio.to_thread(alarms.list_alarms, user_id)
        return [alarm.as_dict() for alarm in found]

    async def events(current: ConversationService, user_id: int, period: str) -> dict:
        if not current.has_personal_access(user_id):
            return {"status": "no_access"}
        calendar = getattr(current.assistant, "calendar", None)
        if not hasattr(calendar, "get_events"):
            return {"status": "not_configured"}
        try:
            data = await asyncio.wait_for(calendar.get_events(period), CALENDAR_TIMEOUT)
        except Exception as exc:  # календарь недоступен: остальное приложение работает
            logger.warning("Мини-приложение: календари недоступны (%s).", type(exc).__name__)
            return {"status": "unavailable"}
        return {"status": "ok", **data}

    @router.post("/api/webapp/state")
    async def state(request: StateRequest, user_id: User, current: Service) -> dict:
        calendar, todo, shopping, user_alarms = await asyncio.gather(
            events(current, user_id, request.period),
            items(current, "todo", user_id),
            items(current, "shopping", user_id),
            alarm_list(user_id),
        )
        return {"calendar": calendar, "todo": todo, "shopping": shopping, "alarms": user_alarms}

    @router.post("/api/webapp/mail")
    async def mail(user_id: User, current: Service) -> dict:
        """Непрочитанные письма отдельным запросом: IMAP медленнее остального дня."""
        if not current.has_mail_access(user_id):
            return {"status": "no_access"}
        overview = getattr(current.assistant, "unread_overview", None)
        if overview is None:
            return {"status": "not_configured"}
        try:
            data = await asyncio.wait_for(overview(MAIL_LIMIT), MAIL_TIMEOUT)
        except Exception as exc:  # почта недоступна: остальное приложение работает
            logger.warning("Мини-приложение: почта недоступна (%s).", type(exc).__name__)
            return {"status": "unavailable"}
        if data is None:
            return {"status": "not_configured"}
        emails = [
            {
                "from": str(item.get("from") or ""),
                "subject": str(item.get("subject") or ""),
                "date": str(item.get("date") or ""),
                "snippet": str(item.get("snippet") or "")[:SNIPPET_LIMIT],
            }
            for item in data.get("emails", [])[:MAIL_LIMIT]
        ]
        return {
            "status": "ok",
            "unread_total": int(data.get("unread_total") or 0),
            "estimate": bool(data.get("unread_total_is_estimate")),
            "emails": emails,
        }

    @router.post("/api/webapp/lists/{kind}")
    async def add_item(kind: ListKindParam, request: ItemCreate, user_id: User, current: Service) -> dict:
        try:
            async with current.lock_for(user_id):
                await current.lists.add(kind, user_id, [request.title])
        except ListInputError as exc:
            raise HTTPException(422, str(exc)) from None
        return {"items": await items(current, kind, user_id)}

    @router.post("/api/webapp/lists/{kind}/{item_id}")
    async def update_item(
        kind: ListKindParam, item_id: Annotated[int, PathParam(ge=1)],
        request: ItemUpdate, user_id: User, current: Service,
    ) -> dict:
        async with current.lock_for(user_id):
            change = await current.lists.change(
                kind, user_id, "complete" if request.done else "reopen", item_id=item_id
            )
        if not change.ok:
            raise HTTPException(404, change.message)
        return {"items": await items(current, kind, user_id)}

    @router.post("/api/webapp/alarms/{alarm_id}/cancel")
    async def cancel_alarm(alarm_id: Annotated[int, PathParam(ge=1)], user_id: User) -> dict:
        if await asyncio.to_thread(alarms.cancel_alarm, user_id, alarm_id) is None:
            raise HTTPException(404, "Будильник не найден или уже сработал.")
        return {"alarms": await alarm_list(user_id)}

    return router
