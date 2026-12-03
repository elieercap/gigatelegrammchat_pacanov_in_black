"""Общие типы протокола ядра и Telegram-воркера."""

from collections.abc import Callable
from enum import StrEnum
from typing import Literal

ListKind = Literal["todo", "shopping"]
ListOperation = Literal["list", "add", "complete", "reopen", "delete"]

MAX_ITEM_ID = 2**63 - 1
MAX_LIST_PAGE = 1_000_000_000
MAX_ITEM_TITLE = 240
MAX_IMAGE_SIZE = 8 * 1024 * 1024
PROGRESS_MEDIA_TYPE = "application/x-ndjson"
REPLY_BUTTON_TOOL = "offer_reply_buttons"
MAX_REPLY_OPTIONS = 4
MAX_REPLY_LABEL = 60


class Stage(StrEnum):
    CONTEXT = "context"
    OCR = "ocr"
    TODO_READ = "todo_read"
    TODO_WRITE = "todo_write"
    SHOPPING_READ = "shopping_read"
    SHOPPING_WRITE = "shopping_write"
    CALENDAR = "calendar"
    REPLY_OPTIONS = "reply_options"
    MAIL = "mail"
    ALARM = "alarm"


Progress = Callable[[Stage], None]

# Кнопки в сообщениях, которые ядро отправляет само (будильники, напоминания, утренняя
# сводка). Формат совпадает с CallbackData Telegram-воркера: «префикс:значение».
SNOOZE_MINUTES = 10
POSTPONE_MINUTES = 15
GoogleIntegration = Literal["gmail", "calendar"]
GOOGLE_INTEGRATIONS: dict[GoogleIntegration, str] = {"gmail": "Gmail", "calendar": "Google Календарь"}
GOOGLE_RECEIPT_PATTERN = r"^[A-Za-z0-9_-]{24}$"
CALENDAR_CONNECTION_KEY = "_calendar_connection"
TOKEN_PATTERN = r"^[A-Za-z0-9_-]{36}$"
OPEN_TODAY_CALLBACK = "menu:today"


def snooze_callback(alarm_id: int) -> str:
    return f"snooze:{alarm_id}"


def postpone_callback(token: str) -> str:
    return f"postpone:{token}"


def open_day_button(webapp_url: str) -> dict[str, object]:
    """Кнопка «Мой день»: мини-приложение, а без него — план на сегодня в чате."""
    if webapp_url:
        return {"text": "📱 Открыть «Мой день»", "web_app": {"url": webapp_url}}
    return {"text": "📅 План на сегодня", "callback_data": OPEN_TODAY_CALLBACK}
