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
