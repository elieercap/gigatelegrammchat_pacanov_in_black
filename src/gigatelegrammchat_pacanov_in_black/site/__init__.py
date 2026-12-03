"""Маршруты админки Telegram-бота."""

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field

from .settings import SettingsError
from .test_chat import TestChats, create_test_chat_router

logger = logging.getLogger(__name__)
STATIC = Path(__file__).with_name("static")


class RestartCoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RestartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    settings: dict[str, str] = Field(default_factory=dict)


def create_router(
    password: str,
    status: Callable[[], Awaitable[dict]],
    restart_bot: Callable[[dict[str, str]], Awaitable[dict]],
    restart_core: Callable[[], Awaitable[None]],
    log_entries: Callable[[], list[str]],
    *,
    database_status: Callable[[], Awaitable[dict]] | None = None,
    save_settings: Callable[[dict[str, str]], Awaitable[dict]] | None = None,
    usage_report: Callable[..., dict] | None = None,
    test_chats: TestChats | None = None,
    log_restart: Callable[[], Awaitable[None]] | None = None,
    environment_status: Callable[[], dict] | None = None,
) -> APIRouter:
    basic = HTTPBasic(realm="Harness admin")

    def authenticate(credentials: Annotated[HTTPBasicCredentials, Depends(basic)]) -> None:
        password_matches = secrets.compare_digest(credentials.password, password)
        if credentials.username != "admin" or not password_matches:
            raise HTTPException(401, "Требуется вход.", headers=basic.make_authenticate_headers())

    def check_admin_request(request: Request) -> None:
        if request.headers.get("X-Admin-Request") != "1":
            raise HTTPException(403, "Запрос отклонён.")

    router = APIRouter(dependencies=[Depends(authenticate)])

    @router.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html", media_type="text/html")

    @router.get("/assets/{name}")
    def asset(name: str) -> FileResponse:
        if name not in {"site.css", "site.js", "dashboard.css", "dashboard.js", "test-chat.css", "test-chat.js"}:
            raise HTTPException(404)
        return FileResponse(STATIC / name)

    @router.get("/api/status")
    async def get_status() -> dict:
        try:
            return await status()
        except (OSError, UnicodeError):
            logger.exception("Не удалось прочитать настройки")
            raise HTTPException(500, "Не удалось прочитать .env. Проверьте логи.") from None

    @router.get("/api/logs")
    async def logs() -> dict[str, list[str]]:
        return {"entries": log_entries()}

    @router.get("/api/environment")
    async def get_environment() -> dict:
        if environment_status is None:
            raise HTTPException(503, "Данные окружения недоступны.")
        return await asyncio.to_thread(environment_status)

    @router.get("/api/usage")
    async def get_usage(
        offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
        telegram_id: Annotated[str, Query(pattern=r"^([1-9][0-9]{0,15})?$")] = "",
        days: Annotated[int, Query(ge=7, le=30)] = 7,
    ) -> dict:
        if days not in (7, 30):
            raise HTTPException(422, "Выберите период 7 или 30 дней.")
        if usage_report is None:
            raise HTTPException(503, "Статистика недоступна.")
        try:
            return await asyncio.to_thread(
                usage_report, offset=offset, limit=limit, user_query=telegram_id, days=days
            )
        except SQLiteError:
            logger.exception("Не удалось прочитать статистику.")
            raise HTTPException(503, "Статистика недоступна.") from None

    @router.get("/api/database")
    async def get_database_status() -> dict[str, str | int]:
        summary = await database_status() if database_status is not None else {}
        if summary.get("status") != "ok":
            return {"status": "unavailable"}
        return {
            "status": "ok",
            "users": summary["users"],
            "sessions": summary["sessions"],
            "messages": summary["messages"],
            "pending_confirmations": summary["pending_confirmations"],
            "shopping_items": summary["shopping_items"],
            "todo_items": summary["todo_items"],
        }

    @router.post("/api/restart", dependencies=[Depends(check_admin_request)])
    async def restart(payload: RestartRequest) -> dict:
        try:
            return await restart_bot(payload.settings)
        except SettingsError as error:
            raise HTTPException(400, str(error)) from None
        except (OSError, UnicodeError):
            logger.exception("Не удалось применить настройки или запустить бота")
            raise HTTPException(500, "Не удалось применить изменения. Проверьте логи.") from None

    @router.post("/api/settings", dependencies=[Depends(check_admin_request)])
    async def update_settings(payload: RestartRequest) -> dict:
        if save_settings is None:
            raise HTTPException(503, "Настройки недоступны.")
        try:
            return await save_settings(payload.settings)
        except SettingsError as error:
            raise HTTPException(400, str(error)) from None
        except (OSError, UnicodeError):
            logger.exception("Не удалось сохранить настройки.")
            raise HTTPException(500, "Не удалось сохранить настройки. Проверьте журнал.") from None

    @router.post("/api/restart-core", status_code=202, dependencies=[Depends(check_admin_request)])
    async def restart_application(
        background_tasks: BackgroundTasks, payload: RestartCoreRequest | None = None
    ) -> dict[str, str]:
        if log_restart is not None:
            await log_restart()
        background_tasks.add_task(restart_core)
        return {"status": "restarting"}

    if test_chats is not None:
        router.include_router(create_test_chat_router(test_chats, check_admin_request))

    return router
