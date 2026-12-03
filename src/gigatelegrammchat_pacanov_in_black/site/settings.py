"""Чтение и обновление параметров бота в .env."""

import os
import shutil
from pathlib import Path
from tempfile import NamedTemporaryFile

from aiogram.utils.token import TokenValidationError, validate_token
from dotenv import dotenv_values, set_key

PROVIDER_KEYS = {"openrouter": "OPENROUTER_API_KEY", "gigachat": "TEAM_KEY"}
SECRETS = ("BOT_TOKEN", *PROVIDER_KEYS.values())
MODELS = ("OPENROUTER_MODEL", "OPENROUTER_TRANSCRIPTION_MODEL", "GIGACHAT_MODEL")
FIELDS = (*SECRETS, "LLM_PROVIDER", *MODELS)
CALENDAR_FIELDS = ("CALENDAR_MCP_URL", "CALENDAR_MCP_OWNER_ID", "CALENDAR_MCP_TOKEN")
READ_FIELDS = (*FIELDS, "MODEL", *CALENDAR_FIELDS)


class SettingsError(ValueError):
    """Настройки, которые можно исправить в админке."""


def read_settings(path: Path) -> dict[str, str]:
    values = dotenv_values(path, encoding="utf-8")
    return {
        name: (value if (value := values.get(name)) is not None else os.getenv(name, "")).strip()
        for name in READ_FIELDS
    }


def validate_settings(values: dict[str, str]) -> None:
    provider = values["LLM_PROVIDER"].lower() or "openrouter"
    if provider not in PROVIDER_KEYS:
        raise SettingsError("Выберите OpenRouter или GigaChat.")
    for name in ("BOT_TOKEN", PROVIDER_KEYS[provider]):
        if not values[name]:
            raise SettingsError(f"Задайте {name}.")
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


def apply_settings(path: Path, updates: dict[str, str]) -> dict[str, str]:
    changes = validate_updates(updates)
    if not changes:
        values = read_settings(path)
        validate_settings(values)
        return values
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        draft = Path(temp.name)
    try:
        if path.exists():
            shutil.copyfile(path, draft)
        for name, value in changes.items():
            set_key(draft, name, value, encoding="utf-8")
        values = read_settings(draft)
        validate_settings(values)
        draft.replace(path)
        return values
    finally:
        draft.unlink(missing_ok=True)


def bot_environment(token: str, core_url: str, core_token: str) -> dict[str, str]:
    env = os.environ.copy()
    for name in (*SECRETS, *CALENDAR_FIELDS, "SITE_ADMIN_PASSWORD", "DATA_DB_PATH"):
        env.pop(name, None)
    env.update(
        BOT_TOKEN=token,
        BOT_CORE_URL=core_url,
        BOT_CORE_TOKEN=core_token,
        BOT_CORE_PARENT_PID=str(os.getpid()),
    )
    return env
