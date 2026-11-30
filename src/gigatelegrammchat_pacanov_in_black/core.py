"""Точка входа и HTTP API прикладного сервиса."""

import argparse
import asyncio
import base64
import logging
import os
import secrets
import sys
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from openai import APIError, APITimeoutError
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .assistant import AssistantService
from .backends import BackendConfig, LLMBackend
from .site import create_router
from .site.journal import Journal
from .site.process import BotProcess
from .site.settings import (
    MODELS,
    SECRETS,
    SettingsError,
    apply_settings,
    bot_environment,
    read_settings,
    validate_settings,
)

app_logger = logging.getLogger(__package__)
logger = app_logger.getChild("core")
ASSISTANT_PATH = "/api/assistant"
MAX_AUDIO_SIZE = 20 * 1024 * 1024
MAX_ENCODED_AUDIO_SIZE = 4 * ((MAX_AUDIO_SIZE + 2) // 3)
MAX_BODY_SIZE = MAX_ENCODED_AUDIO_SIZE + 1024


class AnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["answer"]
    text: str = Field(min_length=1, max_length=65_536)


class TranscribeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["transcribe"]
    audio: str = Field(min_length=1, max_length=MAX_ENCODED_AUDIO_SIZE)


AssistantRequest = TypeAdapter(
    Annotated[AnswerRequest | TranscribeRequest, Field(discriminator="action")]
)


class CoreRuntime:
    def __init__(self, env_path: Path):
        self.journal = Journal()
        self.bot = BotProcess(env_path.absolute().parent, self.journal.bot_line)
        self.env_path = env_path.resolve()
        self.bot_url = ""
        self.bot_token = secrets.token_urlsafe(32)
        self.instance = secrets.token_hex(8)
        self.assistant: AssistantService | None = None
        self.settings_lock = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(self, _app: FastAPI):
        async with httpx.AsyncClient() as client:
            self.model_client = client
            app_logger.addHandler(self.journal)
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
                try:
                    await self.bot.stop()
                finally:
                    app_logger.removeHandler(self.journal)

    def configure_assistant(self, values: dict[str, str]) -> None:
        try:
            config = BackendConfig.from_env(values)
        except ValueError as exc:
            raise SettingsError(str(exc)) from None
        self.assistant = AssistantService(LLMBackend(config, http_client=self.model_client))
        logger.info("Провайдер модели настроен (%s).", config.provider)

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


async def parse_assistant_request(request: Request) -> AnswerRequest | TranscribeRequest:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_SIZE:
            raise HTTPException(413, "Запрос слишком большой.")
        body.extend(chunk)
    try:
        return AssistantRequest.validate_json(body)
    except ValidationError:
        raise HTTPException(422, "Проверьте формат запроса к ассистенту.") from None


def create_app(
    runtime: CoreRuntime, password: str, restart_core: Callable[[], Awaitable[None]]
) -> FastAPI:
    app = FastAPI(lifespan=runtime.lifespan, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.include_router(
        create_router(password, runtime.status, runtime.restart_bot, restart_core, runtime.journal.entries)
    )
    expected_token = f"Bearer {runtime.bot_token}".encode()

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

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post(ASSISTANT_PATH)
    async def assistant_action(request: Request) -> dict[str, str]:
        authorization = request.headers.get("Authorization", "").encode()
        if not secrets.compare_digest(authorization, expected_token):
            raise HTTPException(401, "Требуется доступ к ядру.", headers={"WWW-Authenticate": "Bearer"})
        payload = await parse_assistant_request(request)
        assistant = runtime.assistant
        if assistant is None:
            raise HTTPException(503, "Настройте провайдера модели.")

        try:
            async with asyncio.timeout(45):
                if isinstance(payload, AnswerRequest):
                    result = await assistant.answer(payload.text)
                else:
                    try:
                        audio = base64.b64decode(payload.audio, validate=True)
                    except ValueError:
                        raise HTTPException(422, "Проверьте кодировку аудио.") from None
                    if not 0 < len(audio) <= MAX_AUDIO_SIZE:
                        raise HTTPException(413, "Недопустимый размер аудио.")
                    result = await assistant.transcribe(audio)
        except (APITimeoutError, TimeoutError):
            logger.warning("Провайдер модели не ответил вовремя.")
            raise HTTPException(504, "Провайдер модели не ответил вовремя.") from None
        except APIError as exc:
            logger.warning("Ошибка провайдера модели: %s", type(exc).__name__)
            raise HTTPException(502, "Провайдер модели недоступен.") from None
        return {"result": result}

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
    runtime = CoreRuntime(Path(".env"))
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
