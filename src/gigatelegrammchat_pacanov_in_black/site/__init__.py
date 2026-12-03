"""Маршруты админки Telegram-бота."""

import logging
import secrets
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field

from .settings import SettingsError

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
) -> APIRouter:
    basic = HTTPBasic(realm="Telegram bot admin")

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
        if name not in {"site.css", "site.js"}:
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

    @router.post("/api/restart-core", status_code=202, dependencies=[Depends(check_admin_request)])
    async def restart_application(
        background_tasks: BackgroundTasks, payload: RestartCoreRequest | None = None
    ) -> dict[str, str]:
        background_tasks.add_task(restart_core)
        return {"status": "restarting"}

    return router
