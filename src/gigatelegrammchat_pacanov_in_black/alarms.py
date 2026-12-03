"""Будильники и напоминания о событиях календаря (ТЗ 2.5).

- ``AlarmStore`` хранит будильники, подписки на напоминания и отметки об отправке
  в той же SQLite, что и остальные данные: текст и chat_id зашифрованы, ID
  пользователя заменён HMAC, записи удаляются вместе с пользователем.
- ``UserAlarmTools`` — инструменты агента set_alarm, get_alarms, cancel_alarm и
  set_event_reminders с интерфейсом списков (descriptors / stage / call).
- ``Scheduler`` — фоновая задача ядра: отправляет сработавшие будильники (с кнопкой
  «Отложить»), напоминания за 30 минут до событий (с кнопками «Мой день» и
  «Перенести») и утреннюю сводку через Telegram Bot API без повторов.
"""

import asyncio
import hmac
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from time import time as unix_time
from typing import Any
from zoneinfo import ZoneInfo

from .agent_protocol import (
    CALENDAR_CONNECTION_KEY, POSTPONE_MINUTES, SNOOZE_MINUTES, Stage, open_day_button, postpone_callback, snooze_callback,
)
from .repository import SQLiteRepository

TZ = ZoneInfo("Asia/Yakutsk")
WEEKDAYS_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
REMINDER_MINUTES = 30
MAX_ALARMS_PER_USER = 20
MAX_ALARM_TEXT = 200
TICK_SECONDS = 15
REMINDER_CHECK_SECONDS = 60
RETRY_WINDOW_SECONDS = 600
DIGEST_HOUR = 8
DIGEST_LAST_HOUR = 11
POSTPONE_NAME = "postpone_event"
logger = logging.getLogger(__name__)


def when_text(moment: datetime) -> str:
    local = moment.astimezone(TZ)
    return f"{WEEKDAYS_SHORT[local.weekday()]} {local:%d.%m} {local:%H:%M}"


@dataclass(frozen=True)
class Alarm:
    id: int
    fire_at: float
    text: str

    def as_dict(self) -> dict[str, object]:
        return {"alarm_id": self.id, "when": when_text(datetime.fromtimestamp(self.fire_at, TZ)), "text": self.text}


@dataclass(frozen=True)
class DueAlarm:
    id: int
    chat_id: int
    text: str
    fire_at: float


class AlarmLimitError(ValueError):
    """У пользователя слишком много активных будильников."""


class AlarmStore:
    """Таблицы будильников и напоминаний поверх шифрования SQLiteRepository."""

    def __init__(self, repository: SQLiteRepository) -> None:
        # Используем соединение, шифр и HMAC репозитория, чтобы данные жили по тем же правилам.
        self.repository = repository

    def initialize(self) -> None:
        with self.repository._connection() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS alarms (
                    id INTEGER PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    fire_at REAL NOT NULL,
                    payload BLOB NOT NULL,
                    sent_at REAL
                );
                CREATE INDEX IF NOT EXISTS alarms_due ON alarms(fire_at) WHERE sent_at IS NULL;
                CREATE INDEX IF NOT EXISTS alarms_user ON alarms(user_id, fire_at);
                CREATE TABLE IF NOT EXISTS reminder_subscriptions (
                    user_id TEXT NOT NULL PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                    payload BLOB NOT NULL,
                    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1))
                );
                CREATE TABLE IF NOT EXISTS sent_event_reminders (
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    event_key TEXT NOT NULL,
                    sent_at REAL NOT NULL,
                    PRIMARY KEY (user_id, event_key)
                );
                CREATE TABLE IF NOT EXISTS digest_subscriptions (
                    user_id TEXT NOT NULL PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                    payload BLOB NOT NULL,
                    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
                    last_day TEXT
                );
            """)

    # Будильники ---------------------------------------------------------------

    def add_alarm(self, user_id: int, chat_id: int, fire_at: float, text: str) -> int:
        owner = self.repository._user_scope(user_id)
        payload = self.repository._encrypt({"chat_id": chat_id, "text": text})
        with self.repository._connection() as connection:
            connection.execute("INSERT OR IGNORE INTO users (id) VALUES (?)", (owner,))
            (active,) = connection.execute(
                "SELECT COUNT(*) FROM alarms WHERE user_id = ? AND sent_at IS NULL", (owner,)
            ).fetchone()
            if active >= MAX_ALARMS_PER_USER:
                raise AlarmLimitError(f"Можно держать не больше {MAX_ALARMS_PER_USER} будильников.")
            cursor = connection.execute(
                "INSERT INTO alarms (user_id, fire_at, payload) VALUES (?, ?, ?)", (owner, fire_at, payload)
            )
            return int(cursor.lastrowid)

    def list_alarms(self, user_id: int) -> list[Alarm]:
        owner = self.repository._user_scope(user_id)
        with self.repository._connection() as connection:
            rows = connection.execute(
                "SELECT id, fire_at, payload FROM alarms WHERE user_id = ? AND sent_at IS NULL ORDER BY fire_at, id",
                (owner,),
            ).fetchall()
        return [Alarm(row_id, fire_at, self.repository._decrypt(payload)["text"]) for row_id, fire_at, payload in rows]

    def cancel_alarm(self, user_id: int, alarm_id: int) -> Alarm | None:
        owner = self.repository._user_scope(user_id)
        with self.repository._connection() as connection:
            row = connection.execute(
                "DELETE FROM alarms WHERE id = ? AND user_id = ? AND sent_at IS NULL RETURNING id, fire_at, payload",
                (alarm_id, owner),
            ).fetchone()
        if row is None:
            return None
        return Alarm(row[0], row[1], self.repository._decrypt(row[2])["text"])

    def claim_due(self, now: float) -> list[DueAlarm]:
        """Отмечает сработавшие будильники отправленными до отправки, чтобы не было повторов."""
        with self.repository._connection() as connection:
            rows = connection.execute(
                "UPDATE alarms SET sent_at = ? WHERE sent_at IS NULL AND fire_at <= ? "
                "RETURNING id, fire_at, payload",
                (now, now),
            ).fetchall()
        due = []
        for row_id, fire_at, payload in rows:
            data = self.repository._decrypt(payload)
            due.append(DueAlarm(row_id, int(data["chat_id"]), data["text"], fire_at))
        return sorted(due, key=lambda alarm: (alarm.fire_at, alarm.id))

    def release(self, alarm_id: int) -> None:
        with self.repository._connection() as connection:
            connection.execute("UPDATE alarms SET sent_at = NULL WHERE id = ?", (alarm_id,))

    def snooze(self, user_id: int, alarm_id: int, fire_at: float) -> Alarm | None:
        """Переставляет сработавший будильник пользователя на новое время (одно нажатие — один раз)."""
        owner = self.repository._user_scope(user_id)
        with self.repository._connection() as connection:
            row = connection.execute(
                "UPDATE alarms SET fire_at = ?, sent_at = NULL WHERE id = ? AND user_id = ? AND sent_at IS NOT NULL "
                "RETURNING payload",
                (fire_at, alarm_id, owner),
            ).fetchone()
        if row is None:
            return None
        return Alarm(alarm_id, fire_at, self.repository._decrypt(row[0])["text"])

    # Напоминания о событиях -----------------------------------------------------

    def set_reminders(self, user_id: int, chat_id: int, enabled: bool) -> None:
        owner = self.repository._user_scope(user_id)
        payload = self.repository._encrypt({"user_id": user_id, "chat_id": chat_id})
        with self.repository._connection() as connection:
            connection.execute("INSERT OR IGNORE INTO users (id) VALUES (?)", (owner,))
            connection.execute(
                """INSERT INTO reminder_subscriptions (user_id, payload, enabled) VALUES (?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET payload = excluded.payload, enabled = excluded.enabled""",
                (owner, payload, int(enabled)),
            )

    def reminder_settings(self) -> dict[int, tuple[int, bool]]:
        """Явные настройки напоминаний: user_id -> (chat_id, включены)."""
        with self.repository._connection() as connection:
            rows = connection.execute("SELECT payload, enabled FROM reminder_subscriptions").fetchall()
        settings = {}
        for payload, enabled in rows:
            data = self.repository._decrypt(payload)
            settings[int(data["user_id"])] = (int(data["chat_id"]), bool(enabled))
        return settings

    def event_key(self, event_id: str, start: datetime) -> str:
        message = f"event:{event_id}:{start.isoformat()}".encode()
        return hmac.digest(self.repository._scope_key, message, "sha256").hex()

    def mark_reminded(self, user_id: int, event_key: str, now: float) -> bool:
        owner = self.repository._user_scope(user_id)
        with self.repository._connection() as connection:
            connection.execute("INSERT OR IGNORE INTO users (id) VALUES (?)", (owner,))
            cursor = connection.execute(
                "INSERT OR IGNORE INTO sent_event_reminders (user_id, event_key, sent_at) VALUES (?, ?, ?)",
                (owner, event_key, now),
            )
            return cursor.rowcount == 1

    def unmark_reminded(self, user_id: int, event_key: str) -> None:
        owner = self.repository._user_scope(user_id)
        with self.repository._connection() as connection:
            connection.execute(
                "DELETE FROM sent_event_reminders WHERE user_id = ? AND event_key = ?", (owner, event_key)
            )

    # Утренняя сводка -------------------------------------------------------------

    def set_digest(self, user_id: int, chat_id: int, enabled: bool) -> None:
        owner = self.repository._user_scope(user_id)
        payload = self.repository._encrypt({"user_id": user_id, "chat_id": chat_id})
        with self.repository._connection() as connection:
            connection.execute("INSERT OR IGNORE INTO users (id) VALUES (?)", (owner,))
            connection.execute(
                """INSERT INTO digest_subscriptions (user_id, payload, enabled) VALUES (?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET payload = excluded.payload, enabled = excluded.enabled""",
                (owner, payload, int(enabled)),
            )

    def digest_settings(self) -> dict[int, tuple[int, bool]]:
        """Явные настройки сводки: user_id -> (chat_id, включена)."""
        with self.repository._connection() as connection:
            rows = connection.execute("SELECT payload, enabled FROM digest_subscriptions").fetchall()
        settings = {}
        for payload, enabled in rows:
            data = self.repository._decrypt(payload)
            settings[int(data["user_id"])] = (int(data["chat_id"]), bool(enabled))
        return settings

    def claim_digest(self, user_id: int, chat_id: int, day: str) -> bool:
        """Отмечает сводку за день отправленной; False, если уже отправлена или выключена."""
        owner = self.repository._user_scope(user_id)
        payload = self.repository._encrypt({"user_id": user_id, "chat_id": chat_id})
        with self.repository._connection() as connection:
            connection.execute("INSERT OR IGNORE INTO users (id) VALUES (?)", (owner,))
            cursor = connection.execute(
                """INSERT INTO digest_subscriptions (user_id, payload, enabled, last_day) VALUES (?, ?, 1, ?)
                   ON CONFLICT(user_id) DO UPDATE SET last_day = excluded.last_day
                   WHERE digest_subscriptions.enabled = 1
                     AND (digest_subscriptions.last_day IS NULL OR digest_subscriptions.last_day != excluded.last_day)""",
                (owner, payload, day),
            )
            return cursor.rowcount == 1

    def release_digest(self, user_id: int) -> None:
        with self.repository._connection() as connection:
            connection.execute(
                "UPDATE digest_subscriptions SET last_day = NULL WHERE user_id = ?",
                (self.repository._user_scope(user_id),),
            )

    # Кнопка «Перенести» в напоминании ----------------------------------------------

    def store_postpone(self, user_id: int, chat_id: int, arguments: dict, expires_at: float, now: float) -> str:
        """Сохраняет параметры переноса для кнопки; в Telegram уходит только случайный токен."""
        token = secrets.token_urlsafe(27)
        self.repository.store_confirmation(token, user_id, chat_id, POSTPONE_NAME, arguments, expires_at, now)
        return token

    def purge(self, now: float) -> None:
        with self.repository._connection() as connection:
            connection.execute("DELETE FROM alarms WHERE sent_at IS NOT NULL AND sent_at < ?", (now - 7 * 86400,))
            connection.execute("DELETE FROM sent_event_reminders WHERE sent_at < ?", (now - 3 * 86400,))


# Инструменты агента -----------------------------------------------------------

_DATE_RE = r"^\d{4}-\d{2}-\d{2}$"
_TIME_RE = r"^([01]\d|2[0-3]):[0-5]\d$"


class UserAlarmTools:
    """Будильники пользователя и подписка на напоминания о событиях."""

    def __init__(
        self, store: AlarmStore, user_id: int, chat_id: int, *, reminders: bool,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._user_id = user_id
        self._chat_id = chat_id
        self._reminders = reminders
        self._now = now or (lambda: datetime.now(TZ))

    @property
    def descriptors(self) -> list[dict]:
        tools = [
            {
                "name": "set_alarm",
                "description": (
                    "Поставить будильник: бот пришлёт сообщение в назначенное время. Укажи time (HH:MM "
                    "по Якутску, если date не указана — ближайшее такое время) или in_minutes "
                    "(«через N минут»). text — необязательная подпись."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "time": {"type": "string", "pattern": _TIME_RE},
                        "date": {"type": "string", "pattern": _DATE_RE},
                        "in_minutes": {"type": "integer", "minimum": 1, "maximum": 10080},
                        "text": {"type": "string", "maxLength": MAX_ALARM_TEXT},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_alarms",
                "description": "Показать активные будильники пользователя с их номерами.",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            },
            {
                "name": "cancel_alarm",
                "description": "Отменить будильник по номеру alarm_id из get_alarms или set_alarm.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"alarm_id": {"type": "integer", "minimum": 1}},
                    "required": ["alarm_id"],
                    "additionalProperties": False,
                },
            },
        ]
        if self._reminders:
            tools.append({
                "name": "set_event_reminders",
                "description": (
                    f"Включить или выключить напоминания за {REMINDER_MINUTES} минут до событий "
                    "подключённых календарей."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {"enabled": {"type": "boolean"}},
                    "required": ["enabled"],
                    "additionalProperties": False,
                },
            })
        return tools

    def stage(self, name: str) -> Stage:
        return Stage.ALARM

    def _fire_time(self, arguments: dict) -> datetime:
        now = self._now().astimezone(TZ)
        if arguments.get("in_minutes"):
            return now + timedelta(minutes=int(arguments["in_minutes"]))
        if not arguments.get("time"):
            raise ValueError("Укажи время будильника (time) или через сколько минут (in_minutes).")
        hours, minutes = map(int, arguments["time"].split(":"))
        if arguments.get("date"):
            try:
                day = date.fromisoformat(arguments["date"])
            except ValueError:
                raise ValueError("Укажи дату в формате YYYY-MM-DD.") from None
            moment = datetime.combine(day, time(hours, minutes), TZ)
            if moment <= now:
                raise ValueError(f"Время {when_text(moment)} уже прошло. Уточни у пользователя дату.")
            return moment
        moment = datetime.combine(now.date(), time(hours, minutes), TZ)
        return moment if moment > now else moment + timedelta(days=1)

    async def call(self, name: str, arguments: dict) -> tuple[str, str]:
        try:
            if name == "set_alarm":
                moment = self._fire_time(arguments)
                text = " ".join(str(arguments.get("text") or "").split())[:MAX_ALARM_TEXT] or "Будильник"
                alarm_id = await asyncio.to_thread(
                    self._store.add_alarm, self._user_id, self._chat_id, moment.timestamp(), text
                )
                result = {"ok": True, "alarm_id": alarm_id, "when": when_text(moment), "text": text}
                return _json(result), f"⏰ Будильник #{alarm_id} поставлен на {when_text(moment)}."
            if name == "get_alarms":
                alarms = await asyncio.to_thread(self._store.list_alarms, self._user_id)
                report = "\n".join(
                    f"⏰ #{alarm.id} {when_text(datetime.fromtimestamp(alarm.fire_at, TZ))} — {alarm.text}"
                    for alarm in alarms
                ) or "Активных будильников нет."
                return _json({"alarms": [alarm.as_dict() for alarm in alarms]}), report
            if name == "cancel_alarm":
                alarm = await asyncio.to_thread(self._store.cancel_alarm, self._user_id, int(arguments["alarm_id"]))
                if alarm is None:
                    return _json({"ok": False}), "Будильник не найден или уже сработал."
                return _json({"ok": True, **alarm.as_dict()}), f"Будильник #{alarm.id} отменён."
            if name == "set_event_reminders" and self._reminders:
                enabled = bool(arguments["enabled"])
                await asyncio.to_thread(self._store.set_reminders, self._user_id, self._chat_id, enabled)
                report = (
                    f"Напоминания за {REMINDER_MINUTES} минут до событий включены."
                    if enabled else "Напоминания о событиях выключены."
                )
                return _json({"ok": True, "enabled": enabled}), report
        except (ValueError, KeyError) as exc:
            message = str(exc) if isinstance(exc, ValueError) else "Не хватает параметров."
            return _json({"ok": False, "error": message}), message
        return _json({"ok": False}), "Инструмент недоступен."


class UserToolset:
    """Объединяет наборы пользовательских инструментов под интерфейсом списков."""

    def __init__(self, *toolsets: Any) -> None:
        self._toolsets = toolsets
        self._owners = {item["name"]: toolset for toolset in toolsets for item in toolset.descriptors}

    @property
    def descriptors(self) -> list[dict]:
        return [item for toolset in self._toolsets for item in toolset.descriptors]

    def stage(self, name: str) -> Stage:
        return self._owners[name].stage(name)

    async def call(self, name: str, arguments: dict) -> tuple[str, str]:
        return await self._owners[name].call(name, arguments)


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


# Отправка и планировщик ---------------------------------------------------------

class TelegramNotifier:
    """Отправка сообщений из ядра через Telegram Bot API."""

    def __init__(self, token: str, http: Any) -> None:
        self._url = f"https://api.telegram.org/bot{token}/sendMessage"
        self._http = http

    async def send(
        self, chat_id: int, text: str, buttons: list[list[dict]] | None = None,
    ) -> bool | None:
        """True — отправлено, False — Telegram отказал навсегда, None — можно повторить позже."""
        body: dict[str, object] = {"chat_id": chat_id, "text": text}
        if buttons:
            body["reply_markup"] = {"inline_keyboard": buttons}
        try:
            response = await self._http.request("POST", self._url, json=body, timeout=10)
        except Exception as exc:  # сетевые ошибки HTTP-клиента
            logger.warning("Не удалось отправить сообщение планировщика: %s", type(exc).__name__)
            return None
        if 200 <= response.status_code < 300:
            return True
        if response.status_code == 429 or response.status_code >= 500:
            return None
        logger.warning("Telegram отклонил сообщение планировщика (HTTP %s).", response.status_code)
        return False


@dataclass(frozen=True)
class SchedulerContext:
    notifier: TelegramNotifier | None
    calendar: Any
    owner_id: int | None
    has_access: Callable[[int], bool]
    webapp_url: str = ""
    digest: Callable[[int], Awaitable[str]] | None = None
    calendar_for: Callable[[int], Awaitable[Any]] | None = None


class Scheduler:
    def __init__(
        self, store: AlarmStore, context: Callable[[], SchedulerContext | None], *,
        clock: Callable[[], float] = unix_time,
    ) -> None:
        self._store = store
        self._context = context
        self._clock = clock
        self._last_reminders = 0.0
        self._last_purge = 0.0

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Ошибка планировщика будильников и напоминаний")
            await asyncio.sleep(TICK_SECONDS)

    async def tick(self) -> None:
        context = self._context()
        if context is None or context.notifier is None:
            return
        now = self._clock()
        await self.send_alarms(context, now)
        if now - self._last_reminders >= REMINDER_CHECK_SECONDS:
            self._last_reminders = now
            await self.send_event_reminders(context, now)
            await self.send_digests(context, now)
        if now - self._last_purge >= 3600:
            self._last_purge = now
            await asyncio.to_thread(self._store.purge, now)

    async def send_alarms(self, context: SchedulerContext, now: float) -> None:
        for alarm in await asyncio.to_thread(self._store.claim_due, now):
            label = "" if alarm.text == "Будильник" else f": {alarm.text}"
            when = datetime.fromtimestamp(alarm.fire_at, TZ)
            buttons = [[{"text": f"😴 Отложить на {SNOOZE_MINUTES} мин", "callback_data": snooze_callback(alarm.id)}]]
            sent = await context.notifier.send(alarm.chat_id, f"⏰ Будильник{label} ({when:%H:%M})", buttons)
            if sent is None and now - alarm.fire_at < RETRY_WINDOW_SECONDS:
                await asyncio.to_thread(self._store.release, alarm.id)

    async def send_event_reminders(self, context: SchedulerContext, now: float) -> None:
        if context.calendar_for is None and not hasattr(context.calendar, "upcoming"):
            return
        settings = await asyncio.to_thread(self._store.reminder_settings)
        targets = {
            user_id: chat_id for user_id, (chat_id, enabled) in settings.items()
            if enabled and (context.calendar_for is not None or context.has_access(user_id))
        }
        # Владелец календаря получает напоминания, пока сам их не выключит.
        if context.owner_id is not None and context.owner_id not in settings:
            targets[context.owner_id] = context.owner_id
        if context.calendar_for is None:
            await self._send_calendar_reminders(context, context.calendar, targets, now)
            return

        shared = {}
        for user_id, chat_id in targets.items():
            calendar = await context.calendar_for(user_id)
            if calendar is context.calendar:
                shared[user_id] = chat_id
            elif calendar is not None:
                await self._send_calendar_reminders(context, calendar, {user_id: chat_id}, now)
        await self._send_calendar_reminders(context, context.calendar, shared, now)

    async def _send_calendar_reminders(
        self, context: SchedulerContext, calendar: Any, targets: dict[int, int], now: float,
    ) -> None:
        upcoming = getattr(calendar, "upcoming", None)
        if upcoming is None or not targets:
            return
        connection_id = getattr(calendar, "connection_id", None)
        moment = datetime.fromtimestamp(now, TZ)
        try:
            events = await upcoming(moment, moment + timedelta(minutes=REMINDER_MINUTES, seconds=REMINDER_CHECK_SECONDS))
        except Exception as exc:  # календарь временно недоступен
            logger.warning("Напоминания пропущены: календарь недоступен (%s).", type(exc).__name__)
            return
        for event in events:
            minutes_left = (event.start - moment).total_seconds() / 60
            if event.all_day or not 0 < minutes_left <= REMINDER_MINUTES:
                continue
            event_key = event.public_id if connection_id is None else f"{connection_id}/{event.public_id}"
            key = self._store.event_key(event_key, event.start)
            text = f"🔔 Через {max(1, round(minutes_left))} мин: {event.label} «{event.title}», {event.when()}"
            movable = hasattr(calendar, "prepare") and not getattr(event, "recurring", False)
            for user_id, chat_id in targets.items():
                if not await asyncio.to_thread(self._store.mark_reminded, user_id, key, now):
                    continue
                buttons = [[open_day_button(context.webapp_url)]]
                if movable:
                    later = (event.start + timedelta(minutes=POSTPONE_MINUTES)).astimezone(TZ)
                    arguments = {"event_id": event.public_id, "date": later.date().isoformat(),
                                 "start_time": f"{later:%H:%M}"}
                    if connection_id is not None:
                        arguments[CALENDAR_CONNECTION_KEY] = connection_id
                    token = await asyncio.to_thread(
                        self._store.store_postpone, user_id, chat_id, arguments, event.start.timestamp(), now
                    )
                    buttons.append([{
                        "text": f"⏩ Перенести на {POSTPONE_MINUTES} мин", "callback_data": postpone_callback(token),
                    }])
                if await context.notifier.send(chat_id, text, buttons) is None:
                    await asyncio.to_thread(self._store.unmark_reminded, user_id, key)

    async def send_digests(self, context: SchedulerContext, now: float) -> None:
        """Утренняя сводка раз в день с 08:00 (если ядро было выключено — до 11:00)."""
        moment = datetime.fromtimestamp(now, TZ)
        if context.digest is None or not DIGEST_HOUR <= moment.hour < DIGEST_LAST_HOUR:
            return
        settings = await asyncio.to_thread(self._store.digest_settings)
        targets = {user_id: chat_id for user_id, (chat_id, enabled) in settings.items() if enabled}
        # Владелец получает сводку, пока сам её не выключит.
        if context.owner_id is not None and context.owner_id not in settings:
            targets[context.owner_id] = context.owner_id
        day = moment.date().isoformat()
        for user_id, chat_id in targets.items():
            if not await asyncio.to_thread(self._store.claim_digest, user_id, chat_id, day):
                continue
            try:
                text = await context.digest(user_id)
            except Exception as exc:  # сводка не должна останавливать планировщик
                logger.warning("Не удалось собрать утреннюю сводку: %s", type(exc).__name__)
                await asyncio.to_thread(self._store.release_digest, user_id)
                continue
            if await context.notifier.send(chat_id, text, [[open_day_button(context.webapp_url)]]) is None:
                await asyncio.to_thread(self._store.release_digest, user_id)
