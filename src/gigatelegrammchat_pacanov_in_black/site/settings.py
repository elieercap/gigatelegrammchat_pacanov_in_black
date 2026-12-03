"""Чтение и обновление параметров бота в .env."""

import os
import re
import shutil
from pathlib import Path
from tempfile import NamedTemporaryFile

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramNotFound, TelegramUnauthorizedError
from aiogram.utils.token import TokenValidationError, validate_token
from dotenv import dotenv_values, set_key

from ..backends import PROVIDER_KEYS, selected_provider
from ..gmail import GMAIL_FIELDS, GMAIL_REDIRECT_SETTING

SECRETS = ("BOT_TOKEN", *PROVIDER_KEYS.values())
MODELS = ("OPENROUTER_MODEL", "OPENROUTER_TRANSCRIPTION_MODEL", "GIGACHAT_MODEL")
FIELDS = (*SECRETS, "LLM_PROVIDER", *MODELS)
CALENDAR_FIELDS = ("CALENDAR_MCP_URL", "CALENDAR_MCP_OWNER_ID", "CALENDAR_MCP_TOKEN")
TELEGRAM_ADMIN_IDS = "TELEGRAM_ADMIN_IDS"
ACCESS_FIELDS = ("ASSISTANT_OWNER_ID", "ASSISTANT_DEMO_ACCESS")
GOOGLE_CALENDAR_FIELDS = (
    "GOOGLE_SERVICE_ACCOUNT_JSON", "GOOGLE_CALENDAR_WORK_ID", "GOOGLE_CALENDAR_FAMILY_ID",
)
YANDEX_CALENDAR_FIELDS = (
    "YANDEX_CALDAV_USER", "YANDEX_CALDAV_PASSWORD", "YANDEX_CALENDAR_WORK", "YANDEX_CALENDAR_FAMILY",
)
MAIL_FIELDS = ("MAIL_IMAP_HOST", "MAIL_IMAP_PORT", "MAIL_IMAP_USER", "MAIL_IMAP_PASSWORD")
PERSONAL_FIELDS = (
    *ACCESS_FIELDS, *GOOGLE_CALENDAR_FIELDS, *YANDEX_CALENDAR_FIELDS, *MAIL_FIELDS, *GMAIL_FIELDS, GMAIL_REDIRECT_SETTING,
)
WEBAPP_FIELDS = ("WEBAPP_URL",)
READ_FIELDS = (*FIELDS, "MODEL", *CALENDAR_FIELDS, TELEGRAM_ADMIN_IDS, *PERSONAL_FIELDS, *WEBAPP_FIELDS)


class SettingsError(ValueError):
    """Настройки, которые можно исправить в админке."""


def read_settings(path: Path) -> dict[str, str]:
    values = dotenv_values(path, encoding="utf-8")
    return {
        name: (value if (value := values.get(name)) is not None else os.getenv(name, "")).strip()
        for name in READ_FIELDS
    }


def parse_telegram_admin_ids(value: str) -> frozenset[int]:
    if not value.strip():
        return frozenset()
    ids = [part.strip() for part in value.split(",")]
    if any(not re.fullmatch(r"[1-9][0-9]{0,15}", item) for item in ids):
        raise ValueError("Укажите положительные Telegram ID через запятую.")
    return frozenset(map(int, ids))


def validate_settings(values: dict[str, str], *, require_telegram: bool = True) -> None:
    provider = selected_provider(values)
    if provider not in PROVIDER_KEYS:
        raise SettingsError("Выберите GigaChat или OpenRouter.")
    key = PROVIDER_KEYS[provider]
    if not values[key]:
        raise SettingsError(f"Задайте {key}.")
    if not require_telegram:
        return
    if not values["BOT_TOKEN"]:
        raise SettingsError("Задайте BOT_TOKEN.")
    try:
        validate_token(values["BOT_TOKEN"])
    except TokenValidationError:
        raise SettingsError("Проверьте формат токена Telegram.") from None


def validate_updates(updates: dict[str, str]) -> dict[str, str]:
    changes = {}
    for name, value in updates.items():
        if name not in FIELDS:
            raise SettingsError("Параметр недоступен для изменения.")
        value = value.strip()
        if len(value) > 512 or any(not char.isprintable() for char in value) or "${" in value:
            raise SettingsError(f"Недопустимое значение для {name}.")
        if value or name not in SECRETS:
            changes[name] = value
    return changes


async def check_telegram_token(token: str) -> None:
    if len(token) > 512 or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SettingsError("Проверьте формат токена Telegram.")
    try:
        async with Bot(token).context() as bot:
            webhook = await bot.get_webhook_info(request_timeout=5)
    except (TelegramNotFound, TelegramUnauthorizedError):
        raise SettingsError("Telegram не принял токен. Проверьте его в BotFather.") from None
    except TelegramAPIError:
        raise SettingsError("Не удалось проверить токен через Telegram. Повторите попытку.") from None
    if webhook.url:
        raise SettingsError("У этого бота настроен webhook. Для опроса Telegram выберите бота без webhook.")


def apply_settings(
    path: Path, updates: dict[str, str], *, require_telegram: bool = True
) -> dict[str, str]:
    changes = validate_updates(updates)
    if not changes:
        values = read_settings(path)
        validate_settings(values, require_telegram=require_telegram)
        return values
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        draft = Path(temp.name)
    try:
        if path.exists():
            shutil.copyfile(path, draft)
        for name, value in changes.items():
            set_key(draft, name, value, encoding="utf-8")
        values = read_settings(draft)
        validate_settings(values, require_telegram=require_telegram)
        draft.replace(path)
        return values
    finally:
        draft.unlink(missing_ok=True)


def bot_environment(token: str, core_url: str, core_token: str) -> dict[str, str]:
    env = os.environ.copy()
    for name in (
        *SECRETS, *CALENDAR_FIELDS, TELEGRAM_ADMIN_IDS, *PERSONAL_FIELDS,
        "SITE_ADMIN_PASSWORD", "DATA_DB_PATH",
    ):
        env.pop(name, None)
    env.update(
        BOT_TOKEN=token,
        BOT_CORE_URL=core_url,
        BOT_CORE_TOKEN=core_token,
        BOT_CORE_PARENT_PID=str(os.getpid()),
    )
    return env
