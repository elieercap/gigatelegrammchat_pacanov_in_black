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
from dotenv import dotenv_values
from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .alarms import AlarmStore, Scheduler, SchedulerContext, TelegramNotifier
from .assistant import AssistantService
from .assistant_router import ASSISTANT_PATH, create_assistant_router
from .backends import BackendConfig, LLMBackend, selected_provider
from .calendar_mcp import CalendarMCP
from .conversation import ConversationService
from .gmail import GMAIL_FIELDS, GMAIL_REDIRECT_SETTING, GmailMailTools
from .google_calendar import GoogleCalendarTools
from .google_oauth import GOOGLE_CALLBACK_PATH, GoogleOAuth
from .mail_imap import ImapMailTools
from .mail_tools import UnreadMailTools
from .miniapp import CSP as MINIAPP_CSP, create_miniapp_router, is_miniapp_path
from .repository import SQLiteRepository
from .site import create_router
from .site.deployment import environment_status
from .site.journal import Journal
from .site.process import BotProcess
from .site.test_chat import TestChats
from .site.settings import (
    MODELS,
    SECRETS,
    TELEGRAM_ADMIN_IDS,
    SettingsError,
    apply_settings,
    bot_environment,
    check_telegram_token,
    parse_telegram_admin_ids,
    read_settings,
    validate_settings,
)
from .usage import ActivityEvent
from .yandex_calendar import YandexCalendarTools

app_logger = logging.getLogger(__package__)
logger = app_logger.getChild("core")


class CoreRuntime:
    def __init__(
        self, env_path: Path, database_path: Path | None = None, *, telegram_enabled: bool = True
    ):
        self.journal = Journal()
        self.bot = BotProcess(env_path.absolute().parent, self.journal.bot_line)
        self.env_path = env_path.resolve()
        self.telegram_enabled = telegram_enabled
        self.bot_url = ""
        self.bot_token = secrets.token_urlsafe(32)
        self.instance = secrets.token_hex(8)
        self.repository = SQLiteRepository(
            database_path or self.env_path.parent / ".data" / "assistant.sqlite3"
        )
        self.conversation: ConversationService | None = None
        self.active_model: str | None = None
        self.test_chats = TestChats(self.repository, lambda: self.conversation)
        self.alarm_store = AlarmStore(self.repository)
        self.notifier: TelegramNotifier | None = None
        # Токен Telegram нужен ядру для проверки подписи initData мини-приложения.
        self.telegram_token = ""
        # Адрес мини-приложения для кнопок в сообщениях планировщика.
        self.webapp_url = ""
        self.scheduler = Scheduler(self.alarm_store, self.scheduler_context)
        self.user_locks = tuple(asyncio.Lock() for _ in range(64))
        self.settings_lock = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(self, _app: FastAPI):
        await asyncio.to_thread(self.repository.initialize)
        await asyncio.to_thread(self.alarm_store.initialize)
        await asyncio.to_thread(self.test_chats.initialize)
        async with httpx.AsyncClient() as client:
            self.model_client = client
            app_logger.addHandler(self.journal)
            maintenance = asyncio.create_task(self.clean_expired_data())
            scheduler = asyncio.create_task(self.scheduler.run())
            try:
                try:
                    values = await asyncio.to_thread(read_settings, self.env_path)
                    self.configure_assistant(values)
                    if self.telegram_enabled:
                        validate_settings(values)
                        await self.start_bot(values)
                except SettingsError as exc:
                    logger.info("Сервис ожидает настройки. %s", exc)
                except (OSError, ValueError):
                    logger.exception("Не удалось прочитать настройки или запустить сервис.")
                logger.info("Ядро запущено.")
                await self.record_admin_event("core_start")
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
            webapp_url=self.webapp_url,
            digest=conversation.morning_digest,
            calendar_for=conversation.calendar_for if conversation.google_oauth is not None else None,
        )

    async def clean_expired_data(self) -> None:
        while True:
            try:
                now = time()
                await asyncio.to_thread(self.repository.purge_expired_data, now)
                await asyncio.to_thread(self.test_chats.purge_expired_data, now)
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
        google_oauth = None
        if self.telegram_enabled and values.get(GMAIL_REDIRECT_SETTING, "").strip():
            try:
                google_oauth = GoogleOAuth(values, self.repository, self.model_client)
            except ValueError:
                logger.warning("Проверьте конфигурацию подключения Google через Telegram.")
        self.conversation = ConversationService(
            assistant, self.repository, owner_id, admin_ids=admin_ids, user_locks=self.user_locks,
            demo_access=demo_access, alarms=self.alarm_store, gmail_owner_id=gmail_owner_id, google_oauth=google_oauth,
        )
        self.active_model = config.chat_model
        bot_token = values.get("BOT_TOKEN", "").strip()
        self.telegram_token = bot_token if self.telegram_enabled else ""
        webapp_url = values.get("WEBAPP_URL", "").strip()
        self.webapp_url = webapp_url if webapp_url.startswith("https://") else ""
        self.notifier = (
            TelegramNotifier(bot_token, self.model_client) if self.telegram_enabled and bot_token else None
        )
        logger.info("Провайдер модели настроен (%s).", config.provider)

    def configure_personal_tools(
        self, values: dict[str, str], calendar: object | None, owner_id: int | None
    ) -> tuple[object | None, UnreadMailTools | None, int | None, bool, int | None]:
        """Календари (Google или Яндекс), почта и правило доступа к ним."""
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
        if any(values.get(name) for name in ("YANDEX_CALDAV_USER", "YANDEX_CALDAV_PASSWORD")):
            if calendar is not None:
                logger.warning("Яндекс Календарь не используется: уже подключён другой календарь.")
            else:
                try:
                    calendar = YandexCalendarTools.from_settings(values, self.model_client)
                    logger.info("Яндекс Календарь подключён: %s.", calendar.names)
                except ValueError as exc:
                    logger.warning("Яндекс Календарь выключен. %s", exc)
        mail = None
        gmail_owner_id = None
        redirect_set = bool(values.get(GMAIL_REDIRECT_SETTING, "").strip())
        if values.get("GMAIL_OAUTH_REFRESH_TOKEN", "").strip() or (
            not redirect_set and any(values.get(name) for name in GMAIL_FIELDS)
        ):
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
        environment = bot_environment(values["BOT_TOKEN"], self.bot_url, self.bot_token)
        webapp_url = values.get("WEBAPP_URL", "").strip()
        if webapp_url.startswith("https://"):
            environment["WEBAPP_URL"] = webapp_url
        elif webapp_url:
            logger.warning("WEBAPP_URL должен начинаться с https:// — кнопка мини-приложения выключена.")
        await self.bot.restart(environment)

    async def status(self) -> dict:
        return self.status_data(await asyncio.to_thread(read_settings, self.env_path))

    def status_data(self, values: dict[str, str]) -> dict:
        status, message, pid = self.bot.status()
        if not self.telegram_enabled:
            status, message, pid = "disabled", "", None
        elif status == "stopped":
            try:
                validate_settings(values)
            except SettingsError as exc:
                status, message = "unconfigured", str(exc)
        return {
            "core": {"status": "running", "pid": os.getpid(), "instance": self.instance},
            "status": status,
            "message": message,
            "pid": pid,
            "telegram_enabled": self.telegram_enabled,
            "assistant_ready": self.conversation is not None,
            "active_model": self.active_model,
            "settings": {
                "LLM_PROVIDER": selected_provider(values),
                **{name: values[name] for name in MODELS},
            },
            "configured": {name: bool(values[name]) for name in SECRETS},
        }

    async def record_admin_event(self, action: str, *, provider: str | None = None) -> None:
        try:
            await asyncio.to_thread(
                self.repository.record_activity, ActivityEvent("system", action, provider=provider)
            )
        except SQLiteError:
            logger.warning("Не удалось записать событие админки.")

    async def save_settings(self, updates: dict[str, str]) -> dict:
        async with self.settings_lock:
            if not self.telegram_enabled and "BOT_TOKEN" in updates:
                raise SettingsError("Telegram отключён для этого сервера.")
            token = updates.get("BOT_TOKEN", "").strip()
            if token:
                await check_telegram_token(token)
            values = await asyncio.to_thread(
                apply_settings, self.env_path, updates, require_telegram=bool(token)
            )
            self.configure_assistant(values)
            await self.record_admin_event("settings_updated", provider=selected_provider(values))
            if token:
                await self.start_bot(values)
            return self.status_data(values)

    async def restart_bot(self, updates: dict[str, str]) -> dict:
        if not self.telegram_enabled:
            raise SettingsError("Telegram отключён для этого сервера.")
        async with self.settings_lock:
            token = updates.get("BOT_TOKEN", "").strip()
            if token:
                await check_telegram_token(token)
            values = await asyncio.to_thread(apply_settings, self.env_path, updates)
            self.configure_assistant(values)
            logger.info("Настройки обновлены. Перезапуск бота." if updates else "Перезапуск бота.")
            await self.start_bot(values)
            await self.record_admin_event("telegram_restart")
            return self.status_data(values)


def create_app(
    runtime: CoreRuntime, password: str, restart_core: Callable[[], Awaitable[None]],
    *, password_configured: bool = True,
) -> FastAPI:
    app = FastAPI(lifespan=runtime.lifespan, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.include_router(
        create_router(
            password, runtime.status, runtime.restart_bot, restart_core, runtime.journal.entries,
            database_status=runtime.database_status, save_settings=runtime.save_settings,
            usage_report=runtime.repository.usage_report, test_chats=runtime.test_chats,
            log_restart=lambda: runtime.record_admin_event("core_restart"),
            environment_status=lambda: environment_status(password_configured=password_configured),
        )
    )
    if runtime.telegram_enabled:
        app.include_router(create_assistant_router(runtime.bot_token, lambda: runtime.conversation))
        app.include_router(create_miniapp_router(
            lambda: runtime.telegram_token, lambda: runtime.conversation, runtime.alarm_store
        ))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, _error: RequestValidationError) -> JSONResponse:
        messages = {
            "/api/settings": "Проверьте формат настроек.",
            "/api/usage": "Проверьте Telegram ID и параметры статистики.",
        }
        detail = messages.get(request.url.path, "Проверьте данные запроса.")
        return JSONResponse({"detail": detail}, status_code=422)

    @app.middleware("http")
    async def response_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        if request.url.path == GOOGLE_CALLBACK_PATH:
            response.headers["Referrer-Policy"] = "no-referrer"
        # Мини-приложению нужны скрипт telegram.org и показ во фрейме Telegram Web; админке — нет.
        response.headers["Content-Security-Policy"] = MINIAPP_CSP if is_miniapp_path(request.url.path) else (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get(GOOGLE_CALLBACK_PATH, response_class=PlainTextResponse)
    async def google_callback(
        state: str = Query(default="", max_length=128), code: str = Query(default="", max_length=4096),
    ) -> Response:
        link = runtime.conversation.google_oauth if runtime.conversation is not None else None
        if link is None:
            return PlainTextResponse("Подключение Google выключено.", status_code=503)
        try:
            telegram_url = await link.callback(state, code)
        except (ValueError, httpx.HTTPError):
            return PlainTextResponse(
                "Подключение не завершено. Повтори /gmail или /calendar в личном чате с ботом.", status_code=400,
            )
        except SQLiteError:
            return PlainTextResponse(
                "Подключение временно недоступно. Попробуй позже.", status_code=503,
            )
        return RedirectResponse(telegram_url, status_code=303)

    return app


def log_access_without_oauth_callback(record: logging.LogRecord) -> bool:
    args = record.args
    # Uvicorn передаёт путь со строкой запроса третьим аргументом.
    return not (isinstance(args, tuple) and len(args) == 5
                and str(args[2]).partition("?")[0] == GOOGLE_CALLBACK_PATH)


def main() -> None:
    parser = argparse.ArgumentParser(description="Ядро Telegram-ассистента")
    parser.add_argument("--host", choices=("127.0.0.1", "0.0.0.0"), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    local_env = dotenv_values(".env", encoding="utf-8")
    configured_password = os.getenv("SITE_ADMIN_PASSWORD") or local_env.get("SITE_ADMIN_PASSWORD")
    password = configured_password or secrets.token_urlsafe(24)
    if not password.isascii():
        parser.error("SITE_ADMIN_PASSWORD должен содержать только символы ASCII.")
    logging.basicConfig(level=logging.INFO)
    database_path = os.getenv("DATA_DB_PATH")
    telegram_enabled = os.getenv("TELEGRAM_ENABLED", local_env.get("TELEGRAM_ENABLED") or "true")
    runtime = CoreRuntime(
        Path(os.getenv("SITE_SETTINGS_PATH") or ".env"),
        Path(database_path) if database_path else None,
        telegram_enabled=telegram_enabled.strip().lower() not in {"0", "false", "no", "off"},
    )
    restarting = False

    async def restart_core() -> None:
        nonlocal restarting
        logger.info("Перезапуск ядра из админки.")
        restarting = True
        server.should_exit = True

    app = create_app(runtime, password, restart_core, password_configured=bool(configured_password))
    config = uvicorn.Config(app, host=args.host, port=args.port, timeout_graceful_shutdown=10)
    logging.getLogger("uvicorn.access").addFilter(log_access_without_oauth_callback)
    server = uvicorn.Server(config)
    with config.bind_socket() as listener:
        port = listener.getsockname()[1]
        runtime.bot_url = f"http://127.0.0.1:{port}{ASSISTANT_PATH}"
        if not configured_password:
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
