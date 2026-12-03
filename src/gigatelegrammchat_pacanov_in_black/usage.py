"""Учёт вызовов провайдера и событий без хранения содержимого запросов."""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from sqlite3 import Error as SQLiteError
from time import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .repository import SQLiteRepository

logger = logging.getLogger(__name__)
METADATA_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@+\-]{0,199}")


@dataclass(frozen=True)
class ActivityEvent:
    source: str
    action: str
    status: str = "ok"
    user_id: int | None = None
    provider: str | None = None
    model: str | None = None
    tool: str | None = None
    at: float = field(default_factory=time)
    input_tokens: int | None = None
    cached_tokens: int | None = None
    output_tokens: int | None = None


@dataclass
class Activity:
    source: str
    action: str
    user_id: int | None
    status: str = "ok"
    events: list[ActivityEvent] = field(default_factory=list)


active_activity: ContextVar[Activity | None] = ContextVar("active_usage_activity", default=None)


@asynccontextmanager
async def track_activity(
    repository: SQLiteRepository, source: str, action: str, user_id: int | None = None,
) -> AsyncIterator[Activity]:
    activity = Activity(source, action, user_id)
    subject_version = None
    if user_id is not None:
        try:
            subject_version = await asyncio.to_thread(repository.begin_activity, source, user_id, time())
        except SQLiteError:
            logger.warning("Не удалось начать учёт активности.")
    token = active_activity.set(activity)
    try:
        yield activity
    except asyncio.CancelledError:
        activity.status = "cancelled"
        raise
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        activity.status = "denied" if status in (401, 403) else "error"
        raise
    finally:
        active_activity.reset(token)
        event = ActivityEvent(source, action, activity.status, user_id)
        try:
            if user_id is None or subject_version is not None:
                await asyncio.to_thread(repository.record_activity, event, activity.events, subject_version)
        except SQLiteError:
            logger.warning("Не удалось сохранить статистику активности.")


def _member(value: object, key: str) -> object:
    return value.get(key) if isinstance(value, Mapping) else getattr(value, key, None)


def _tokens(value: object, key: str) -> int | None:
    count = _member(value, key)
    return count if type(count) is int and 0 <= count <= 2**53 - 1 else None


def record_model_call(
    provider: str, model: str, operation: str, usage: object = None, *, status: str = "ok",
) -> None:
    activity = active_activity.get()
    if activity is None:
        return
    input_tokens = _tokens(usage, "prompt_tokens")
    if input_tokens is None:
        input_tokens = _tokens(usage, "input_tokens")
    output_tokens = _tokens(usage, "completion_tokens")
    if output_tokens is None:
        output_tokens = _tokens(usage, "output_tokens")
    cached_tokens = _tokens(_member(usage, "prompt_tokens_details"), "cached_tokens")
    if cached_tokens is None:
        cached_tokens = _tokens(_member(usage, "input_tokens_details"), "cached_tokens")
    if cached_tokens is None:
        cached_tokens = _tokens(usage, "cached_tokens")
    activity.events.append(ActivityEvent(
        activity.source, operation, status, activity.user_id,
        provider if METADATA_LABEL.fullmatch(provider) else "unknown",
        model if METADATA_LABEL.fullmatch(model) else "unknown",
        input_tokens=input_tokens, cached_tokens=cached_tokens, output_tokens=output_tokens,
    ))


def record_tool_call(tool: str, *, status: str = "ok") -> None:
    activity = active_activity.get()
    if activity is not None and METADATA_LABEL.fullmatch(tool):
        activity.events.append(ActivityEvent(
            activity.source, "tool", status, activity.user_id, tool=tool,
        ))
