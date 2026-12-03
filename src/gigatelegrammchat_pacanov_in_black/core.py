"""Точка входа и HTTP API прикладного сервиса."""

import argparse
import asyncio
import logging
import os
import secrets
import sys
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from sqlite3 import Error as SQLiteError
from time import time

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .alarms import AlarmStore, Scheduler, SchedulerContext, TelegramNotifier
from .assistant import AssistantService
from .assistant_router import ASSISTANT_PATH, create_assistant_router
from .backends import BackendConfig, LLMBackend
from .calendar_mcp import CalendarMCP
from .conversation import ConversationService
from .gmail import GMAIL_FIELDS, GmailMailTools
from .gmail_link import GmailLink
from fastapi.responses import PlainTextResponse
from .google_calendar import GoogleCalendarTools
from .mail_imap import ImapMailTools
from .mail_tools import UnreadMailTools
from .repository import SQLiteRepository
from .site import create_router
from .site.journal import Journal
from .site.process import BotProcess
from .site.settings import (
    MODELS,
    SECRETS,
    TELEGRAM_ADMIN_IDS,
    SettingsError,
    apply_settings,
    bot_environment,
    parse_telegram_admin_ids,
    read_settings,
    validate_settings,
)

app_logger = logging.getLogger(__package__)
logger = app_logger.getChild("core")


class CoreRuntime:
    def __init__(self, env_path: Path, database_path: Path | None = None):
        self.journal = Journal()
        self.bot = BotProcess(env_path.absolute().parent, self.journal.bot_line)
        self.env_path = env_path.resolve()
        self.bot_url = ""
        self.bot_token = secrets.token_urlsafe(32)
        self.instance = secrets.token_hex(8)
        self.repository = SQLiteRepository(
            database_path or self.env_path.parent / ".data" / "assistant.sqlite3"
        )
        self.conversation: ConversationService | None = None
        self.alarm_store = AlarmStore(self.repository)
        self.notifier: TelegramNotifier | None = None
        self.scheduler = Scheduler(self.alarm_store, self.scheduler_context)
        self.user_locks = tuple(asyncio.Lock() for _ in range(64))
        self.settings_lock = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(self, _app: FastAPI):
        await asyncio.to_thread(self.repository.initialize)
        await asyncio.to_thread(self.alarm_store.initialize)
        async with httpx.AsyncClient() as client:
            self.model_client = client
            app_logger.addHandler(self.journal)
            maintenance = asyncio.create_task(self.clean_expired_data())
            scheduler = asyncio.create_task(self.scheduler.run())
            try:
                try:
                    values = await asyncio.to_thread(read_settings, self.env_path)
                    self.configure_assistant(values)
                    validate_settings(values)
                    await self.start_bot(values)
                except SettingsError as exc:
                    logger.info("Бот ожидает настройки. %s", exc)
                except (OSError, ValueError):
                    logger.exception("Не удалось прочитать настройки или запустить бота")
                logger.info("Ядро запущено.")
                yield
            finally:
                maintenance.cancel()
                scheduler.cancel()
                try:
                    with suppress(asyncio.CancelledError):
                        await maintenance
                    with suppress(asyncio.CancelledError):
                        await scheduler
                finally:
                    try:
                        await self.bot.stop()
                    finally:
                        app_logger.removeHandler(self.journal)

    def scheduler_context(self) -> SchedulerContext | None:
        conversation = self.conversation
        if conversation is None:
            return None
        return SchedulerContext(
            notifier=self.notifier,
            calendar=getattr(conversation.assistant, "calendar", None),
            owner_id=conversation.owner_id,
            has_access=conversation.has_personal_access,
        )

    async def clean_expired_data(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.repository.purge_expired_data, time())
            except SQLiteError:
                logger.warning("Не удалось очистить истёкшие записи ассистента.")
            await asyncio.sleep(3600)

    def configure_assistant(self, values: dict[str, str]) -> None:
        try:
            config = BackendConfig.from_env(values)
        except ValueError as exc:
            raise SettingsError(str(exc)) from None
        calendar = None
        owner_id = None
        calendar_url = values.get("CALENDAR_MCP_URL", "")
        if calendar_url:
            try:
                configured_owner = int(
                    values.get("CALENDAR_MCP_OWNER_ID", "") or values.get("ASSISTANT_OWNER_ID", "")
                )
                if configured_owner <= 0:
                    raise ValueError
                calendar = CalendarMCP(
                    calendar_url, values.get("CALENDAR_MCP_TOKEN", "")
                )
                owner_id = configured_owner
            except ValueError:
                logger.warning("Календарь выключен. Проверьте CALENDAR_MCP_URL и CALENDAR_MCP_OWNER_ID.")
        calendar, mail, owner_id, demo_access, gmail_owner_id = self.configure_personal_tools(
            values, calendar, owner_id
        )
        try:
            admin_ids = parse_telegram_admin_ids(values.get(TELEGRAM_ADMIN_IDS, ""))
        except ValueError:
            admin_ids = frozenset()
            logger.warning("Проверьте TELEGRAM_ADMIN_IDS. Администрирование в Telegram выключено.")
        assistant = AssistantService(LLMBackend(config, http_client=self.model_client), calendar, mail)
        gmail_link = None
        if values.get("GMAIL_OAUTH_REDIRECT_URI"):
            try:
                gmail_link = GmailLink(values, self.repository, self.model_client)
            except (ValueError, KeyError):
                logger.warning("Проверьте конфигурацию подключения Gmail из Telegram.")
        self.conversation = ConversationService(
            assistant, self.repository, owner_id, admin_ids=admin_ids, user_locks=self.user_locks,
            demo_access=demo_access, alarms=self.alarm_store, gmail_owner_id=gmail_owner_id, gmail_link=gmail_link,
        )
        bot_token = values.get("BOT_TOKEN", "").strip()
        self.notifier = TelegramNotifier(bot_token, self.model_client) if bot_token else None
        logger.info("Провайдер модели настроен (%s).", config.provider)

    def configure_personal_tools(
        self, values: dict[str, str], calendar: object | None, owner_id: int | None
    ) -> tuple[object | None, UnreadMailTools | None, int | None, bool, int | None]:
        """Google-календари, почта и правило доступа к ним."""
        demo_access = values.get("ASSISTANT_DEMO_ACCESS", "").strip().lower() in {"1", "true", "yes", "on"}
        owner_text = values.get("ASSISTANT_OWNER_ID", "").strip()
        assistant_owner_id = None
        if owner_text:
            try:
                assistant_owner_id, = parse_telegram_admin_ids(owner_text)
            except ValueError:
                logger.warning("ASSISTANT_OWNER_ID должен быть числовым Telegram ID.")
        owner_id = owner_id or assistant_owner_id
        if calendar is None and values.get("GOOGLE_SERVICE_ACCOUNT_JSON", ""):
            try:
                calendar = GoogleCalendarTools.from_settings(values, self.model_client)
                logger.info("Google-календари подключены: %s.", ", ".join(calendar.calendars))
            except ValueError as exc:
                logger.warning("Google-календари выключены. %s", exc)
        mail = None
        gmail_owner_id = None
        if values.get('GMAIL_OAUTH_REFRESH_TOKEN') or (not values.get('GMAIL_OAUTH_REDIRECT_URI') and any(values.get(name) for name in GMAIL_FIELDS)):
            try:
                if assistant_owner_id is None:
                    raise ValueError("Для доступа к Gmail задайте ASSISTANT_OWNER_ID.")
                mail = GmailMailTools.from_settings(values, self.model_client)
                gmail_owner_id = assistant_owner_id
                logger.info("Настроен Gmail API для владельца.")
            except ValueError as exc:
                logger.warning("Gmail выключен. %s", exc)
        elif any(values.get(name) for name in ("MAIL_IMAP_HOST", "MAIL_IMAP_USER", "MAIL_IMAP_PASSWORD")):
            try:
                mail = ImapMailTools.from_settings(values)
                logger.info("Почта IMAP подключена (%s).", mail.host)
            except ValueError as exc:
                logger.warning("Почта выключена. %s", exc)
        if (calendar is not None or mail is not None) and owner_id is None and not demo_access:
            logger.warning(
                "Календари и почта никому не доступны: задайте ASSISTANT_OWNER_ID или ASSISTANT_DEMO_ACCESS=true."
            )
        return calendar, mail, owner_id, demo_access, gmail_owner_id

    async def database_status(self) -> dict:
        try:
            return await asyncio.to_thread(self.repository.status, time())
        except SQLiteError:
            logger.warning("Не удалось получить состояние базы данных.")
            return {"status": "unavailable"}

    async def start_bot(self, values: dict[str, str]) -> None:
        await self.bot.restart(bot_environment(values["BOT_TOKEN"], self.bot_url, self.bot_token))

    async def status(self) -> dict:
        return self.status_data(await asyncio.to_thread(read_settings, self.env_path))

    def status_data(self, values: dict[str, str]) -> dict:
        status, message, pid = self.bot.status()
        if status == "stopped":
            try:
                validate_settings(values)
            except SettingsError as exc:
                status, message = "unconfigured", str(exc)
        return {
            "core": {"status": "running", "pid": os.getpid(), "instance": self.instance},
            "status": status,
            "message": message,
            "pid": pid,
            "settings": {
                "LLM_PROVIDER": values["LLM_PROVIDER"].lower() or "openrouter",
                **{name: values[name] for name in MODELS},
            },
            "configured": {name: bool(values[name]) for name in SECRETS},
        }

    async def restart_bot(self, updates: dict[str, str]) -> dict:
        async with self.settings_lock:
            values = await asyncio.to_thread(apply_settings, self.env_path, updates)
            self.configure_assistant(values)
            logger.info("Настройки обновлены. Перезапуск бота." if updates else "Перезапуск бота.")
            await self.start_bot(values)
            return self.status_data(values)


def create_app(
    runtime: CoreRuntime, password: str, restart_core: Callable[[], Awaitable[None]]
) -> FastAPI:
    app = FastAPI(lifespan=runtime.lifespan, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.include_router(
        create_router(
            password, runtime.status, runtime.restart_bot, restart_core, runtime.journal.entries,
            database_status=runtime.database_status,
        )
    )
    app.include_router(create_assistant_router(runtime.bot_token, lambda: runtime.conversation))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, _error: RequestValidationError) -> JSONResponse:
        return JSONResponse({"detail": "Проверьте формат настроек."}, status_code=422)

    @app.middleware("http")
    async def response_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/auth/google", response_class=PlainTextResponse)
    async def gmail_callback(state: str = "", code: str = ""):
        link = runtime.conversation.gmail_link if runtime.conversation else None
        if not link:
            return PlainTextResponse("Подключение Gmail выключено.", status_code=503)
        try:
            receipt = await link.callback(state, code)
        except (ValueError, httpx.HTTPError):
            return PlainTextResponse("Подключение не завершено. Повторите /gmail в личном чате.", status_code=400)
        return PlainTextResponse(f"Вернитесь в свой личный чат с ботом и отправьте команду:\n/gmail {receipt}",
                                 headers={"Referrer-Policy": "no-referrer"})

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Ядро Telegram-ассистента")
    parser.add_argument("--host", choices=("127.0.0.1", "0.0.0.0"), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    password = os.getenv("SITE_ADMIN_PASSWORD") or secrets.token_urlsafe(24)
    if not password.isascii():
        parser.error("SITE_ADMIN_PASSWORD должен содержать только символы ASCII.")
    logging.basicConfig(level=logging.INFO)
    database_path = os.getenv("DATA_DB_PATH")
    runtime = CoreRuntime(Path(".env"), Path(database_path) if database_path else None)
    restarting = False

    async def restart_core() -> None:
        nonlocal restarting
        logger.info("Перезапуск ядра из админки.")
        restarting = True
        server.should_exit = True

    app = create_app(runtime, password, restart_core)
    config = uvicorn.Config(app, host=args.host, port=args.port, timeout_graceful_shutdown=10)
    server = uvicorn.Server(config)
    with config.bind_socket() as listener:
        port = listener.getsockname()[1]
        runtime.bot_url = f"http://127.0.0.1:{port}{ASSISTANT_PATH}"
        if not os.getenv("SITE_ADMIN_PASSWORD"):
            print(f"Вход в админку: admin / {password}", flush=True)
        server.run(sockets=[listener])

    if restarting:
        executable = sys.executable
        command = [executable, "-m", "gigatelegrammchat_pacanov_in_black.core"]
        os.execve(
            executable,
            [*command, "--host", args.host, "--port", str(port)],
            {**os.environ, "SITE_ADMIN_PASSWORD": password},
        )


if __name__ == "__main__":
    main()
