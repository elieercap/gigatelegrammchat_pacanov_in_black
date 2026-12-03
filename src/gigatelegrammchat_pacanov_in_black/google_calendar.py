"""Рабочий и семейный календари как инструменты ассистента; здесь же реализация для Google.

Базовый класс CalendarTools повторяет интерфейс календарного клиента MCP: ``list_tools()`` и ``call_tool()``,
поэтому ядро и шлюз подтверждений работают с ним без изменений. Авторизация идёт
через сервисный аккаунт Google: JWT подписывается ключом из JSON-файла, обмен
на токен и запросы к Calendar API выполняются переданным HTTP-клиентом.
"""

import asyncio
import base64
import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Protocol
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .calendar_mcp import MCPError
from .google_tokens import GoogleAccessExpired, GoogleRefreshToken, TOKEN_URL

TZ = ZoneInfo("Asia/Yakutsk")
SCOPE = "https://www.googleapis.com/auth/calendar.events"
PERSONAL_EVENTS_SCOPE = "https://www.googleapis.com/auth/calendar.events.owned"
DEFAULT_TOKEN_URI = TOKEN_URL
API_BASE = "https://www.googleapis.com/calendar/v3"
REQUEST_TIMEOUT = 15
MAX_EVENTS_PER_CALENDAR = 100
WEEKDAYS_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
CALENDAR_LABELS = {"work": "Работа", "family": "Семья", "personal": "Личный"}
CALENDAR_GENITIVE = {"work": "рабочем", "family": "семейном", "personal": "личном"}
DATE_RE = r"^\d{4}-\d{2}-\d{2}$"
TIME_RE = r"^([01]\d|2[0-3]):[0-5]\d$"
EVENT_ID_RE = r"^(work|family|personal):[A-Za-z0-9_-]{1,1024}$"
PERIOD_RE = r"^(today|tomorrow|week|\d{4}-\d{2}-\d{2})$"

PROMPT = (
    "Календари: work — рабочий, family — семейный. Для просмотра вызывай get_calendar_events: "
    "date принимает today, tomorrow, week или дату YYYY-MM-DD, calendars — work, family или оба "
    "(по умолчанию оба). События уже объединены и отсортированы по времени, у каждого есть пометка "
    "[Работа] или [Семья]: сохраняй порядок и пометки в ответе. Для создания события выбери "
    "календарь по смыслу просьбы, а если он неясен, уточни. Для переноса или отмены сначала найди "
    "событие через get_calendar_events и передай его event_id. Даты передавай в формате YYYY-MM-DD, "
    "время — HH:MM по Якутску."
)

logger = logging.getLogger(__name__)


class HTTPClient(Protocol):
    async def request(self, method: str, url: str, **kwargs: Any) -> Any: ...


class CalendarTokens(Protocol):
    async def token(self) -> str: ...


class CalendarInputError(ValueError):
    """Параметры операции с календарём некорректны. Текст показывается модели."""


@dataclass(frozen=True)
class Event:
    calendar: str
    event_id: str
    title: str
    start: datetime
    end: datetime
    all_day: bool
    recurring: bool = False

    @property
    def label(self) -> str:
        return f"[{CALENDAR_LABELS[self.calendar]}]"

    @property
    def public_id(self) -> str:
        return f"{self.calendar}:{self.event_id}"

    def when(self) -> str:
        return describe_time(self.start, self.end, self.all_day)

    def as_dict(self) -> dict[str, str]:
        return {
            "calendar": self.label,
            "title": self.title,
            "when": self.when(),
            "event_id": self.public_id,
        }


def _day(value: datetime | date) -> str:
    return f"{WEEKDAYS_SHORT[value.weekday()]} {value:%d.%m}"


def describe_time(start: datetime, end: datetime, all_day: bool = False) -> str:
    if all_day:
        last = (end - timedelta(days=1)).date() if end > start else start.date()
        if last == start.date():
            return f"{_day(start)}, весь день"
        return f"{_day(start)} – {_day(last)}, весь день"
    if start.date() == end.date():
        return f"{_day(start)} {start:%H:%M}–{end:%H:%M}"
    return f"{_day(start)} {start:%H:%M} – {_day(end)} {end:%H:%M}"


def load_service_account(value: str) -> dict[str, str]:
    """Принимает JSON-ключ сервисного аккаунта как есть или в Base64 (одной строкой)."""
    text = value.strip()
    if not text:
        raise ValueError("Ключ сервисного аккаунта Google пуст.")
    if not text.startswith("{"):
        try:
            text = base64.b64decode(text + "=" * (-len(text) % 4)).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            raise ValueError("GOOGLE_SERVICE_ACCOUNT_JSON должен быть JSON или Base64 от JSON.") from None
    try:
        data = json.loads(text)
    except ValueError:
        raise ValueError("GOOGLE_SERVICE_ACCOUNT_JSON содержит некорректный JSON.") from None
    if not isinstance(data, dict) or data.get("type") != "service_account":
        raise ValueError("Нужен JSON-ключ сервисного аккаунта Google (type=service_account).")
    for field in ("client_email", "private_key"):
        if not isinstance(data.get(field), str) or not data[field]:
            raise ValueError(f"В ключе сервисного аккаунта нет поля {field}.")
    return data


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class ServiceAccountTokens:
    """Получает и кэширует OAuth-токен сервисного аккаунта."""

    def __init__(self, account: Mapping[str, str], http: HTTPClient, clock: Callable[[], float]):
        try:
            key = serialization.load_pem_private_key(account["private_key"].encode(), password=None)
        except (ValueError, TypeError):
            raise ValueError("Не удалось прочитать private_key сервисного аккаунта.") from None
        if not isinstance(key, rsa.RSAPrivateKey):
            raise ValueError("Ключ сервисного аккаунта должен быть RSA.")
        self._key = key
        self._email = account["client_email"]
        self._key_id = account.get("private_key_id") or ""
        token_uri = account.get("token_uri") or DEFAULT_TOKEN_URI
        parts = urlsplit(token_uri)
        if parts.scheme != "https" or not (parts.hostname or "").endswith(".googleapis.com"):
            token_uri = DEFAULT_TOKEN_URI
        self._token_uri = token_uri
        self._http = http
        self._clock = clock
        self._token = ""
        self._expires = 0.0
        self._lock = asyncio.Lock()

    def assertion(self, now: int) -> str:
        header = {"alg": "RS256", "typ": "JWT"}
        if self._key_id:
            header["kid"] = self._key_id
        claims = {
            "iss": self._email, "scope": SCOPE, "aud": self._token_uri,
            "iat": now, "exp": now + 3600,
        }
        signing_input = ".".join(
            _b64url(json.dumps(part, separators=(",", ":")).encode()) for part in (header, claims)
        )
        signature = self._key.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
        return f"{signing_input}.{_b64url(signature)}"

    async def token(self) -> str:
        async with self._lock:
            now = self._clock()
            if self._token and now < self._expires - 60:
                return self._token
            response = await self._http.request(
                "POST", self._token_uri, timeout=REQUEST_TIMEOUT,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": self.assertion(int(now)),
                },
            )
            if response.status_code != 200:
                logger.warning("Google не выдал токен сервисному аккаунту (HTTP %s).", response.status_code)
                raise MCPError("Не удалось авторизоваться в Google Calendar.")
            payload = response.json()
            self._token = payload["access_token"]
            self._expires = now + float(payload.get("expires_in", 3600))
            return self._token


class CalendarTools:
    """Инструменты get/create/reschedule/cancel поверх подключённых календарей.

    Объединение, сортировка, метки, проверка времени и тексты подтверждений общие;
    подклассы реализуют доступ к конкретному сервису: _list, _fetch, _insert, _move, _remove.
    """

    trusted_results = True
    prompt = PROMPT
    missing_message = "Укажите хотя бы один календарь."

    def __init__(self, calendars: Mapping[str, str], *, now: Callable[[], datetime] | None = None) -> None:
        self.calendars = {key: value for key, value in calendars.items() if key in CALENDAR_LABELS and value}
        if not self.calendars:
            raise ValueError(self.missing_message)
        self._now = now or (lambda: datetime.now(TZ))

    async def _list(self, key: str, start: datetime, end: datetime) -> list[Event]:
        raise NotImplementedError

    async def _fetch(self, key: str, event_id: str) -> Event | None:
        raise NotImplementedError

    async def _insert(self, key: str, title: str, start: datetime, end: datetime) -> Event | None:
        raise NotImplementedError

    async def _move(self, event: Event, start: datetime, end: datetime) -> Event | None:
        raise NotImplementedError

    async def _remove(self, event: Event) -> None:
        raise NotImplementedError

    # Описание инструментов --------------------------------------------------

    async def list_tools(self) -> list[dict]:
        keys = list(self.calendars)
        calendar_enum = {"type": "string", "enum": keys}
        calendar_names = ", ".join(f"{CALENDAR_LABELS[key]} ({key})" for key in keys)
        time_fields = {
            "date": {"type": "string", "pattern": DATE_RE, "description": "Дата YYYY-MM-DD"},
            "start_time": {"type": "string", "pattern": TIME_RE, "description": "Время начала HH:MM"},
            "duration_minutes": {
                "type": "integer", "minimum": 5, "maximum": 1440,
                "description": "Длительность в минутах",
            },
        }
        event_id = {"type": "string", "pattern": EVENT_ID_RE, "description": "event_id из get_calendar_events"}
        return [
            {
                "name": "get_calendar_events",
                "description": (
                    f"События из календарей {calendar_names}, отсортированные по времени, с пометкой календаря."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "date": {
                            "type": "string", "pattern": PERIOD_RE,
                            "description": "today, tomorrow, week (7 дней с сегодняшнего) или дата YYYY-MM-DD",
                        },
                        "calendars": {
                            "type": "array", "items": calendar_enum, "minItems": 1, "uniqueItems": True,
                            "description": "Какие календари показать; по умолчанию все",
                        },
                    },
                    "required": ["date"],
                },
            },
            {
                "name": "create_calendar_event",
                "description": f"Создать событие в календаре {calendar_names}. Требует подтверждения пользователя.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "calendar": calendar_enum,
                        "title": {"type": "string", "minLength": 1, "maxLength": 200},
                        **time_fields,
                    },
                    "required": ["calendar", "title", "date", "start_time"],
                },
            },
            {
                "name": "reschedule_calendar_event",
                "description": "Перенести событие на другое время. Требует подтверждения пользователя.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"event_id": event_id, **time_fields},
                    "required": ["event_id", "date", "start_time"],
                },
            },
            {
                "name": "cancel_calendar_event",
                "description": "Отменить (удалить) событие. Требует подтверждения пользователя.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"event_id": event_id},
                    "required": ["event_id"],
                },
            },
        ]

    # Вызов инструментов -----------------------------------------------------

    async def call_tool(self, name: str, arguments: dict) -> dict:
        try:
            if name == "get_calendar_events":
                data = await self.get_events(arguments.get("date", "today"), arguments.get("calendars"))
            elif name == "create_calendar_event":
                data = await self._create(arguments)
            elif name == "reschedule_calendar_event":
                data = await self._reschedule(arguments)
            elif name == "cancel_calendar_event":
                data = await self._cancel(arguments)
            else:
                raise CalendarInputError("Неизвестная операция с календарём.")
        except CalendarInputError as exc:
            return {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
        return {"structuredContent": data}

    async def prepare(self, name: str, arguments: dict) -> tuple[bool, str]:
        """Проверяет изменение и готовит понятный текст подтверждения.

        Возвращает (True, текст подтверждения) или (False, сообщение об ошибке для модели).
        """
        try:
            if name == "create_calendar_event":
                calendar = self._calendar_key(arguments.get("calendar"))
                start, end = self._interval(arguments, default_minutes=60)
                return True, (
                    f"Создать событие в {CALENDAR_GENITIVE[calendar]} календаре?\n\n"
                    f"«{arguments['title'].strip()}»\n{describe_time(start, end)}"
                )
            if name == "reschedule_calendar_event":
                event = await self._event(arguments["event_id"])
                start, end = self._interval(arguments, default_minutes=self._minutes(event))
                return True, (
                    f"Перенести событие {event.label} «{event.title}»?\n\n"
                    f"Было: {event.when()}\nСтанет: {describe_time(start, end)}"
                )
            if name == "cancel_calendar_event":
                event = await self._event(arguments["event_id"])
                return True, f"Отменить событие {event.label} «{event.title}»?\n\n{event.when()}"
        except CalendarInputError as exc:
            return False, str(exc)
        except MCPError:
            return False, "Календарь сейчас недоступен. Сообщи об этом пользователю."
        return False, "Неизвестная операция с календарём."

    # Чтение -----------------------------------------------------------------

    def _range(self, period: str) -> tuple[datetime, datetime, str]:
        today = self._now().astimezone(TZ).date()
        if period == "today":
            start, days, title = today, 1, "сегодня"
        elif period == "tomorrow":
            start, days, title = today + timedelta(days=1), 1, "завтра"
        elif period == "week":
            start, days, title = today, 7, "неделя"
        else:
            try:
                start = date.fromisoformat(period)
            except ValueError:
                raise CalendarInputError("Укажи date как today, tomorrow, week или YYYY-MM-DD.") from None
            days, title = 1, "день"
        end = start + timedelta(days=days)
        last = end - timedelta(days=1)
        span = _day(start) if days == 1 else f"{_day(start)} – {_day(last)}"
        return (
            datetime.combine(start, time(0), TZ),
            datetime.combine(end, time(0), TZ),
            f"{title}: {span}",
        )

    async def get_events(self, period: str, calendars: list[str] | None = None) -> dict:
        start, end, title = self._range(period)
        keys = [key for key in (calendars or list(self.calendars)) if key in self.calendars]
        if not keys:
            raise CalendarInputError("Такой календарь не подключён.")
        results = await asyncio.gather(
            *(self._list(key, start, end) for key in keys), return_exceptions=True
        )
        events: list[Event] = []
        errors = []
        for key, result in zip(keys, results):
            if isinstance(result, BaseException):
                if not isinstance(result, MCPError):
                    logger.warning("Ошибка чтения календаря %s: %r", key, result)
                errors.append(f"Календарь {CALENDAR_LABELS[key]} сейчас недоступен.")
            else:
                events.extend(result)
        events.sort(key=lambda item: (item.start, item.end, item.calendar, item.title))
        data: dict[str, object] = {
            "period": title,
            "calendars": [CALENDAR_LABELS[key] for key in keys],
            "events": [event.as_dict() for event in events],
        }
        if errors:
            data["errors"] = errors
        if errors and len(errors) == len(keys):
            raise MCPError("Календари недоступны.")
        return data

    async def upcoming(self, start: datetime, end: datetime) -> list[Event]:
        """События всех подключённых календарей в интервале, для напоминаний планировщика."""
        results = await asyncio.gather(
            *(self._list(key, start, end) for key in self.calendars), return_exceptions=True
        )
        events = [event for result in results if not isinstance(result, BaseException) for event in result]
        return sorted(events, key=lambda item: (item.start, item.calendar, item.title))

    # Запись -----------------------------------------------------------------

    def _calendar_key(self, value: object) -> str:
        if not isinstance(value, str) or value not in self.calendars:
            names = ", ".join(f"{key} ({CALENDAR_LABELS[key]})" for key in self.calendars)
            raise CalendarInputError(f"Выбери календарь: {names}.")
        return value

    def _interval(self, arguments: dict, *, default_minutes: int) -> tuple[datetime, datetime]:
        try:
            day = date.fromisoformat(arguments["date"])
            hours, minutes = map(int, arguments["start_time"].split(":"))
            start = datetime.combine(day, time(hours, minutes), TZ)
        except (KeyError, ValueError, AttributeError):
            raise CalendarInputError("Укажи дату YYYY-MM-DD и время начала HH:MM.") from None
        if start < self._now() - timedelta(minutes=5):
            raise CalendarInputError(
                f"Время {_day(start)} {start:%H:%M} уже прошло. Уточни у пользователя дату."
            )
        duration = int(arguments.get("duration_minutes") or default_minutes)
        return start, start + timedelta(minutes=duration)

    @staticmethod
    def _minutes(event: Event) -> int:
        return max(5, int((event.end - event.start).total_seconds() // 60)) if not event.all_day else 60

    def _split_id(self, public_id: object) -> tuple[str, str]:
        if not isinstance(public_id, str) or not re.fullmatch(EVENT_ID_RE, public_id):
            raise CalendarInputError("Неверный event_id. Найди событие через get_calendar_events.")
        key, event_id = public_id.split(":", 1)
        if key not in self.calendars:
            raise CalendarInputError("Этот календарь не подключён.")
        return key, event_id

    async def _event(self, public_id: object) -> Event:
        key, event_id = self._split_id(public_id)
        event = await self._fetch(key, event_id)
        if event is None:
            raise CalendarInputError("Событие не найдено. Найди его заново через get_calendar_events.")
        if event.recurring:
            raise CalendarInputError(
                "Это повторяющееся событие. Перенести или отменить его можно в приложении календаря."
            )
        return event

    async def _create(self, arguments: dict) -> dict:
        key = self._calendar_key(arguments.get("calendar"))
        start, end = self._interval(arguments, default_minutes=60)
        title = " ".join(str(arguments.get("title", "")).split())[:200]
        if not title:
            raise CalendarInputError("Укажи название события.")
        event = await self._insert(key, title, start, end) or Event(key, "", title, start, end, False)
        return {"message": f"Событие создано: {event.label} «{event.title}», {event.when()}.", **event.as_dict()}

    async def _reschedule(self, arguments: dict) -> dict:
        event = await self._event(arguments.get("event_id"))
        start, end = self._interval(arguments, default_minutes=self._minutes(event))
        moved = await self._move(event, start, end) or Event(
            event.calendar, event.event_id, event.title, start, end, False
        )
        return {"message": f"Событие перенесено: {moved.label} «{moved.title}», {moved.when()}.", **moved.as_dict()}

    async def _cancel(self, arguments: dict) -> dict:
        event = await self._event(arguments.get("event_id"))
        await self._remove(event)
        return {"message": f"Событие отменено: {event.label} «{event.title}», {event.when()}."}


class GoogleCalendarTools(CalendarTools):
    """Доступ к подключённым календарям через Google Calendar API v3."""

    missing_message = "Укажите хотя бы один ID календаря (GOOGLE_CALENDAR_WORK_ID / GOOGLE_CALENDAR_FAMILY_ID)."

    def __init__(
        self,
        account: Mapping[str, str] | CalendarTokens,
        calendars: Mapping[str, str],
        http: HTTPClient,
        *,
        now: Callable[[], datetime] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        super().__init__(calendars, now=now)
        self._http = http
        self._tokens = (
            ServiceAccountTokens(account, http, clock or (lambda: self._now().timestamp()))
            if isinstance(account, Mapping) else account
        )

    @classmethod
    def from_settings(cls, values: Mapping[str, str], http: HTTPClient) -> "GoogleCalendarTools":
        account = load_service_account(values.get("GOOGLE_SERVICE_ACCOUNT_JSON", ""))
        return cls(account, {
            "work": values.get("GOOGLE_CALENDAR_WORK_ID", "").strip(),
            "family": values.get("GOOGLE_CALENDAR_FAMILY_ID", "").strip(),
        }, http)

    async def _list(self, key: str, start: datetime, end: datetime) -> list[Event]:
        payload = await self._api("GET", f"/calendars/{quote(self.calendars[key], safe='')}/events", params={
            "timeMin": start.isoformat(), "timeMax": end.isoformat(),
            "singleEvents": "true", "orderBy": "startTime",
            "maxResults": str(MAX_EVENTS_PER_CALENDAR), "timeZone": "Asia/Yakutsk",
        })
        events = []
        for raw in payload.get("items", []) if isinstance(payload, dict) else []:
            event = self._parse(key, raw)
            if event is not None:
                events.append(event)
        return events

    @staticmethod
    def _parse(key: str, raw: object) -> Event | None:
        if not isinstance(raw, dict) or raw.get("status") == "cancelled":
            return None
        start, end = raw.get("start") or {}, raw.get("end") or {}
        try:
            if "dateTime" in start:
                begin = datetime.fromisoformat(start["dateTime"]).astimezone(TZ)
                finish = datetime.fromisoformat(end.get("dateTime", start["dateTime"])).astimezone(TZ)
                all_day = False
            elif "date" in start:
                first = date.fromisoformat(start["date"])
                last = date.fromisoformat(end.get("date") or start["date"])
                begin = datetime.combine(first, time(0), TZ)
                finish = datetime.combine(max(last, first + timedelta(days=1)), time(0), TZ)
                all_day = True
            else:
                return None
        except (TypeError, ValueError):
            return None
        title = " ".join(str(raw.get("summary") or "(без названия)").split())[:200]
        return Event(key, str(raw.get("id", "")), title, begin, finish, all_day)

    def _event_path(self, key: str, event_id: str) -> str:
        return f"/calendars/{quote(self.calendars[key], safe='')}/events/{quote(event_id, safe='')}"

    async def _fetch(self, key: str, event_id: str) -> Event | None:
        payload = await self._api("GET", self._event_path(key, event_id), missing_ok=True)
        return self._parse(key, payload) if payload is not None else None

    @staticmethod
    def _time_body(start: datetime, end: datetime) -> dict:
        return {
            "start": {"dateTime": start.isoformat(), "timeZone": "Asia/Yakutsk"},
            "end": {"dateTime": end.isoformat(), "timeZone": "Asia/Yakutsk"},
        }

    async def _insert(self, key: str, title: str, start: datetime, end: datetime) -> Event | None:
        payload = await self._api(
            "POST", f"/calendars/{quote(self.calendars[key], safe='')}/events",
            json={"summary": title, **self._time_body(start, end)},
        )
        return self._parse(key, payload)

    async def _move(self, event: Event, start: datetime, end: datetime) -> Event | None:
        payload = await self._api(
            "PATCH", self._event_path(event.calendar, event.event_id), json=self._time_body(start, end)
        )
        return self._parse(event.calendar, payload)

    async def _remove(self, event: Event) -> None:
        await self._api("DELETE", self._event_path(event.calendar, event.event_id), missing_ok=True)

    # HTTP -------------------------------------------------------------------

    async def _api(self, method: str, path: str, *, missing_ok: bool = False, **kwargs: Any) -> Any:
        try:
            token = await self._tokens.token()
        except GoogleAccessExpired:
            raise MCPError("Доступ к Google Календарю истёк. Подключи его заново командой /calendar.") from None
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            raise MCPError("Не удалось авторизоваться в Google Calendar.") from None
        try:
            response = await self._http.request(
                method, API_BASE + path, timeout=REQUEST_TIMEOUT,
                headers={"Authorization": f"Bearer {token}"}, **kwargs,
            )
        except Exception as exc:  # сетевые ошибки HTTP-клиента
            logger.warning("Google Calendar недоступен: %s", type(exc).__name__)
            raise MCPError("Google Calendar недоступен.") from None
        if missing_ok and response.status_code in (404, 410):
            return None
        if response.status_code == 204:
            return {}
        if not 200 <= response.status_code < 300:
            logger.warning("Google Calendar ответил HTTP %s на %s.", response.status_code, method)
            raise MCPError("Google Calendar не выполнил запрос.")
        return response.json()


class PersonalGoogleCalendar(GoogleCalendarTools):
    prompt = (
        "Доступен только основной личный Google Календарь (personal). Для просмотра вызови get_calendar_events. "
        "Для создания используй calendar=personal. Для переноса или отмены сначала найди event_id в календаре. "
        "Если пользователь просит другой календарь, уточни, можно ли использовать личный. "
        "Время передавай в формате HH:MM по Якутску, даты — в формате YYYY-MM-DD."
    )

    def __init__(self, http: HTTPClient, tokens: GoogleRefreshToken, connection_id: str) -> None:
        super().__init__(tokens, {"personal": "primary"}, http)
        self.connection_id = connection_id
