"""Яндекс Календарь через CalDAV: рабочий и семейный календари одного аккаунта.

Вход — логин Яндекса и пароль приложения типа «Календарь (CalDAV)», без облака и
банковской карты. Календари находятся по названию («Работа», «Семья») через
стандартное обнаружение CalDAV: current-user-principal → calendar-home-set → список
коллекций. События читаются REPORT-запросом с фильтром по времени, создаются PUT,
переносятся заменой DTSTART/DTEND в исходном iCalendar (остальные поля сохраняются)
и удаляются DELETE.

Повторяющиеся события только показываются. Если сервер не разворачивает их сам,
простые правила (ежедневно, по дням недели, ежемесячно, ежегодно) разворачиваются
здесь; сложные правила пропускаются, чтобы не показать неверное время.
"""

import asyncio
import base64
import calendar as month_calendar
import logging
import re
import uuid
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import quote, unquote, urljoin, urlsplit
from xml.etree import ElementTree
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .calendar_mcp import MCPError
from .google_calendar import REQUEST_TIMEOUT, TZ, CalendarInputError, CalendarTools, Event, HTTPClient

DEFAULT_URL = "https://caldav.yandex.ru/"
DEFAULT_NAMES = {"work": "Работа", "family": "Семья"}
NS = {"d": "DAV:", "c": "urn:ietf:params:xml:ns:caldav"}
XML_HEADERS = {"Content-Type": "application/xml; charset=utf-8"}
ICS_HEADERS = {"Content-Type": "text/calendar; charset=utf-8"}
WEEKDAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]
MAX_CANDIDATES = 50_000
logger = logging.getLogger(__name__)

_PROPFIND = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop>{}</d:prop></d:propfind>'
)
_QUERY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
    "<d:prop><d:getetag/><c:calendar-data/></d:prop>"
    '<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
    '<c:time-range start="{start}" end="{end}"/>'
    "</c:comp-filter></c:comp-filter></c:filter></c:calendar-query>"
)
_DURATION = re.compile(r"^([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")
_BYDAY = re.compile(r"^([+-]?\d{1,2})?(MO|TU|WE|TH|FR|SA|SU)$")

Props = dict[str, list[tuple[dict[str, str], str]]]


# iCalendar ------------------------------------------------------------------------


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def _encode_id(href: str) -> str:
    return base64.urlsafe_b64encode(href.encode()).rstrip(b"=").decode("ascii")


def _decode_id(event_id: str) -> str:
    try:
        return base64.urlsafe_b64decode(event_id + "=" * (-len(event_id) % 4)).decode()
    except (ValueError, UnicodeDecodeError):
        return ""


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _unescape(text: str) -> str:
    return re.sub(r"\\([\\;,nN])", lambda m: "\n" if m.group(1) in "nN" else m.group(1), text)


def unfold(text: str) -> list[str]:
    return [line for line in re.sub(r"\r?\n[ \t]", "", text).splitlines() if line.strip()]


def _split_property(line: str) -> tuple[str, dict[str, str], str] | None:
    """NAME;PARAM=V:value → (NAME, {PARAM: V}, value); двоеточия в кавычках не делят строку."""
    quoted = False
    for index, char in enumerate(line):
        if char == '"':
            quoted = not quoted
        elif char == ":" and not quoted:
            head, value = line[:index], line[index + 1:]
            break
    else:
        return None
    name, *raw_params = re.split(r';(?=(?:[^"]*"[^"]*")*[^"]*$)', head)
    params = {}
    for item in raw_params:
        param, _, param_value = item.partition("=")
        params[param.strip().upper()] = param_value.strip('"')
    return name.strip().upper(), params, value


def _components(ics: str) -> list[Props]:
    """Свойства верхнего уровня каждого VEVENT; вложенные VALARM пропускаются."""
    found, current, depth = [], None, 0
    for line in unfold(ics):
        upper = line.strip().upper()
        if upper == "BEGIN:VEVENT":
            current, depth = {}, 0
        elif upper == "END:VEVENT":
            if current is not None:
                found.append(current)
            current = None
        elif current is None:
            continue
        elif upper.startswith("BEGIN:"):
            depth += 1
        elif upper.startswith("END:"):
            depth = max(0, depth - 1)
        elif not depth and (parsed := _split_property(line)) is not None:
            name, params, value = parsed
            current.setdefault(name, []).append((params, value))
    return found


def _zone(params: Mapping[str, str]) -> ZoneInfo:
    try:
        return ZoneInfo(params["TZID"]) if params.get("TZID") else TZ
    except (ZoneInfoNotFoundError, ValueError):
        return TZ


def _parse_time(params: Mapping[str, str], value: str) -> tuple[datetime, bool]:
    """Время iCalendar в его собственном поясе и признак «весь день»."""
    value = value.strip()
    if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", value):
        return datetime.combine(date(int(value[:4]), int(value[4:6]), int(value[6:8])), time(0), TZ), True
    moment = datetime.strptime(value[:15], "%Y%m%dT%H%M%S")
    if value.upper().endswith("Z"):
        return moment.replace(tzinfo=UTC), False
    return moment.replace(tzinfo=_zone(params)), False


def _parse_duration(value: str) -> timedelta | None:
    match = _DURATION.match(value.strip().upper())
    if match is None:
        return None
    sign, weeks, days, hours, minutes, seconds = match.groups()
    delta = timedelta(
        weeks=int(weeks or 0), days=int(days or 0), hours=int(hours or 0),
        minutes=int(minutes or 0), seconds=int(seconds or 0),
    )
    return -delta if sign == "-" else delta


def _first(props: Props, name: str) -> tuple[dict[str, str], str] | None:
    values = props.get(name)
    return values[0] if values else None


def _instants(props: Props, name: str) -> set[datetime]:
    """Все значения EXDATE/RECURRENCE-ID как моменты UTC."""
    found = set()
    for params, value in props.get(name, []):
        for part in value.split(","):
            try:
                found.add(_parse_time(params, part)[0].astimezone(UTC))
            except ValueError:
                continue
    return found


def _rule(value: str) -> dict[str, str]:
    return {key.strip(): item.strip() for key, _, item in
            (part.partition("=") for part in value.upper().split(";")) if item}


def _nth_weekday(year: int, month: int, weekday: int, number: int) -> int | None:
    last = month_calendar.monthrange(year, month)[1]
    if number > 0:
        day = 1 + (weekday - date(year, month, 1).weekday()) % 7 + (number - 1) * 7
    else:
        day = last - (date(year, month, last).weekday() - weekday) % 7 + (number + 1) * 7
    return day if 1 <= day <= last else None


def _candidates(start: datetime, rule: Mapping[str, str]) -> Iterator[datetime] | None:
    """Начала повторений по правилу RRULE или None, если правило не поддерживается."""
    freq = rule.get("FREQ")
    interval = int(rule.get("INTERVAL", "1") or 1) if rule.get("INTERVAL", "1").isdigit() else 0
    unsupported = set(rule) - {"FREQ", "INTERVAL", "COUNT", "UNTIL", "BYDAY", "WKST", "BYMONTHDAY", "BYMONTH"}
    if interval < 1 or unsupported:
        return None
    if rule.get("BYMONTHDAY", str(start.day)) != str(start.day) or rule.get("BYMONTH", str(start.month)) != str(
        start.month
    ):
        return None
    days = []
    for item in filter(None, rule.get("BYDAY", "").split(",")):
        match = _BYDAY.match(item)
        if match is None:
            return None
        days.append((int(match.group(1)) if match.group(1) else 0, WEEKDAYS.index(match.group(2))))
    plain = sorted({weekday for number, weekday in days if not number})
    if any(number for number, _ in days) and (freq != "MONTHLY" or plain):
        return None

    def daily() -> Iterator[datetime]:
        step = 0
        while True:
            moment = start + timedelta(days=step * interval)
            if not plain or moment.weekday() in plain:
                yield moment
            step += 1

    def weekly() -> Iterator[datetime]:
        monday, step = start - timedelta(days=start.weekday()), 0
        while True:
            base = monday + timedelta(weeks=step * interval)
            for weekday in plain or [start.weekday()]:
                if (moment := base + timedelta(days=weekday)) >= start:
                    yield moment
            step += 1

    def monthly() -> Iterator[datetime]:
        step = 0
        while True:
            index = start.month - 1 + step * interval
            year, month = start.year + index // 12, index % 12 + 1
            step += 1
            if days:
                numbers = sorted(filter(None, (_nth_weekday(year, month, weekday, number) for number, weekday in days)))
                for day in numbers:
                    if (moment := start.replace(year=year, month=month, day=day)) >= start:
                        yield moment
            elif start.day <= month_calendar.monthrange(year, month)[1]:
                yield start.replace(year=year, month=month)

    def yearly() -> Iterator[datetime]:
        step = 0
        while True:
            year = start.year + step * interval
            step += 1
            if start.month != 2 or start.day != 29 or month_calendar.isleap(year):
                yield start.replace(year=year)

    if freq == "DAILY":
        return daily()
    if freq == "WEEKLY":
        return weekly()
    if freq == "MONTHLY":
        return monthly()
    if freq == "YEARLY" and not days:
        return yearly()
    return None


def _occurrences(start: datetime, all_day: bool, props: Props, not_before: datetime, before: datetime) -> list[datetime]:
    """Повторения события, начинающиеся в [not_before, before), без исключённых дат."""
    rule = _rule(props["RRULE"][0][1])
    candidates = _candidates(start, rule)
    if candidates is None:
        logger.info("Правило повторения %s не поддерживается, событие пропущено.", rule.get("FREQ", "?"))
        return []
    count = int(rule["COUNT"]) if rule.get("COUNT", "").isdigit() else None
    until = None
    if "UNTIL" in rule:
        try:
            until, until_is_date = _parse_time({}, rule["UNTIL"])
            if until_is_date and not all_day:
                until += timedelta(days=1, seconds=-1)
        except ValueError:
            until = None
    excluded = _instants(props, "EXDATE")
    found = []
    for number, moment in enumerate(candidates, start=1):
        if (
            number > MAX_CANDIDATES or moment >= before
            or (count is not None and number > count)
            or (until is not None and moment > until)
        ):
            break
        if moment >= not_before and moment.astimezone(UTC) not in excluded:
            found.append(moment)
    return found


def parse_events(
    key: str, href: str, ics: str, start: datetime | None = None, end: datetime | None = None
) -> list[Event]:
    """События ресурса iCalendar; с интервалом — только пересекающие его, с развёрнутыми повторениями."""
    components = [props for props in _components(ics) if "DTSTART" in props]
    moved = set().union(*(_instants(props, "RECURRENCE-ID") for props in components))
    events = []
    for props in components:
        status = _first(props, "STATUS")
        if status is not None and status[1].strip().upper() == "CANCELLED":
            continue
        try:
            first, all_day = _parse_time(*props["DTSTART"][0])
            if (dtend := _first(props, "DTEND")) is not None:
                length = _parse_time(*dtend)[0] - first
            elif (raw := _first(props, "DURATION")) is not None and (parsed := _parse_duration(raw[1])):
                length = parsed
            else:
                length = timedelta(days=1) if all_day else timedelta()
        except (ValueError, TypeError):
            continue
        length = max(length, timedelta(days=1) if all_day else timedelta())
        summary = _first(props, "SUMMARY")
        title = " ".join(_unescape(summary[1] if summary else "").split())[:200] or "(без названия)"
        recurring = "RRULE" in props or "RECURRENCE-ID" in props
        starts = [first]
        if "RRULE" in props and "RECURRENCE-ID" not in props and start is not None and end is not None:
            starts = [
                moment for moment in _occurrences(first, all_day, props, start - length, end)
                if moment.astimezone(UTC) not in moved
            ]
        for moment in starts:
            finish = moment + length
            if start is not None and end is not None and not (
                moment < end and (finish > start or moment == start)
            ):
                continue
            events.append(Event(
                key, _encode_id(href), title, moment.astimezone(TZ), finish.astimezone(TZ), all_day, recurring,
            ))
    return events


def replace_times(ics: str, start: datetime, end: datetime) -> str:
    """Меняет время первого VEVENT, сохраняя остальные поля события."""
    result, in_event, nested, done = [], False, 0, False
    for line in unfold(ics):
        upper = line.strip().upper()
        if upper == "BEGIN:VEVENT" and not done:
            in_event = True
            result += [line, f"DTSTART:{_utc(start)}", f"DTEND:{_utc(end)}"]
            continue
        if in_event:
            if upper == "END:VEVENT":
                in_event, done = False, True
            elif upper.startswith("BEGIN:"):
                nested += 1
            elif upper.startswith("END:"):
                nested = max(0, nested - 1)
            elif not nested:
                name = re.split(r"[;:]", upper, maxsplit=1)[0]
                if name in ("DTSTART", "DTEND", "DURATION"):
                    continue
                if name == "SEQUENCE":
                    number = line.partition(":")[2].strip()
                    line = f"SEQUENCE:{int(number) + 1 if number.isdigit() else 1}"
        result.append(line)
    return "\r\n".join(result) + "\r\n"


def new_event(uid: str, title: str, start: datetime, end: datetime, stamp: datetime) -> str:
    return "\r\n".join([
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//gigabot//assistant//RU", "CALSCALE:GREGORIAN",
        "BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{_utc(stamp)}", f"DTSTART:{_utc(start)}",
        f"DTEND:{_utc(end)}", f"SUMMARY:{_escape(title)}", "END:VEVENT", "END:VCALENDAR", "",
    ])


# WebDAV ---------------------------------------------------------------------------


def _multistatus(text: str) -> list[tuple[str, ElementTree.Element]]:
    """Пары (href, prop) из ответа 207 Multi-Status; учитываются только свойства со статусом 200."""
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError:
        raise MCPError("Яндекс Календарь вернул некорректный ответ.") from None
    found = []
    for response in root.findall("d:response", NS):
        href = (response.findtext("d:href", "", NS) or "").strip()
        for propstat in response.findall("d:propstat", NS):
            status = propstat.findtext("d:status", "", NS) or ""
            prop = propstat.find("d:prop", NS)
            if prop is not None and " 200" in status:
                found.append((href, prop))
    return found


def _first_href(found: list[tuple[str, ElementTree.Element]], path: str) -> str:
    for _href, prop in found:
        value = (prop.findtext(path, "", NS) or "").strip()
        if value:
            return value
    return ""


def _path(href: str) -> str:
    return urlsplit(href).path if "://" in href else href


class YandexCalendarTools(CalendarTools):
    """Рабочий и семейный календари Яндекса по CalDAV."""

    missing_message = "Укажите названия календарей (YANDEX_CALENDAR_WORK / YANDEX_CALENDAR_FAMILY)."

    def __init__(
        self, user: str, password: str, calendars: Mapping[str, str], http: HTTPClient, *,
        base_url: str = DEFAULT_URL, now: Callable[[], datetime] | None = None,
    ) -> None:
        if not user or not password:
            raise ValueError("Укажите YANDEX_CALDAV_USER и пароль приложения YANDEX_CALDAV_PASSWORD.")
        super().__init__(calendars, now=now)
        self.user = user
        self._auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
        self._http = http
        self._base = base_url if base_url.endswith("/") else base_url + "/"
        self._host = urlsplit(self._base).netloc
        self._hrefs: dict[str, str] | None = None
        self._lock = asyncio.Lock()

    @classmethod
    def from_settings(cls, values: Mapping[str, str], http: HTTPClient) -> "YandexCalendarTools":
        return cls(
            values.get("YANDEX_CALDAV_USER", "").strip(),
            values.get("YANDEX_CALDAV_PASSWORD", "").strip(),
            {key: values.get(f"YANDEX_CALENDAR_{key.upper()}", "").strip() or name
             for key, name in DEFAULT_NAMES.items()},
            http,
            base_url=values.get("YANDEX_CALDAV_URL", "").strip() or DEFAULT_URL,
        )

    @property
    def names(self) -> str:
        return ", ".join(f"«{name}»" for name in self.calendars.values())

    # HTTP и обнаружение календарей --------------------------------------------

    async def _request(self, method: str, href: str, *, body: str = "", depth: str | None = None,
                       headers: Mapping[str, str] | None = None, missing_ok: bool = False):
        url = urljoin(self._base, href)
        if urlsplit(url).netloc != self._host:
            raise MCPError("Адрес календаря вне сервера CalDAV.")
        request_headers = {"Authorization": self._auth, **(headers or {})}
        if depth is not None:
            request_headers["Depth"] = depth
        try:
            response = await self._http.request(
                method, url, content=body.encode() if body else None,
                headers=request_headers, timeout=REQUEST_TIMEOUT, follow_redirects=True,
            )
        except Exception as exc:  # сетевые ошибки HTTP-клиента
            logger.warning("Яндекс Календарь недоступен: %s", type(exc).__name__)
            raise MCPError("Яндекс Календарь недоступен.") from None
        if response.status_code in (401, 403):
            logger.warning("Яндекс Календарь отклонил вход: проверьте логин и пароль приложения CalDAV.")
            raise MCPError("Яндекс Календарь отклонил вход.")
        if missing_ok and response.status_code in (404, 410):
            return None
        if response.status_code == 412:
            raise CalendarInputError("Событие только что изменили в календаре. Найди его заново и повтори.")
        if not 200 <= response.status_code < 300:
            logger.warning("Яндекс Календарь ответил HTTP %s на %s.", response.status_code, method)
            raise MCPError("Яндекс Календарь не выполнил запрос.")
        return response

    async def _propfind(self, href: str, props: str, depth: str = "0") -> list[tuple[str, ElementTree.Element]]:
        response = await self._request("PROPFIND", href, body=_PROPFIND.format(props), depth=depth,
                                       headers=XML_HEADERS)
        return _multistatus(response.text)

    async def _calendar_home(self) -> str:
        found = await self._propfind("", "<d:current-user-principal/>")
        principal = _first_href(found, "d:current-user-principal/d:href")
        if principal:
            home = _first_href(await self._propfind(principal, "<c:calendar-home-set/>"), "c:calendar-home-set/d:href")
            if home:
                return _path(home)
        return f"/calendars/{quote(self.user)}/"

    async def _discover(self) -> dict[str, str]:
        hrefs = {key: value for key, value in self.calendars.items() if value.startswith("/")}
        if len(hrefs) == len(self.calendars):
            return hrefs
        collections = {}
        for href, prop in await self._propfind(await self._calendar_home(), "<d:displayname/><d:resourcetype/>", "1"):
            if prop.find("d:resourcetype/c:calendar", NS) is not None:
                name = (prop.findtext("d:displayname", "", NS) or "").strip()
                collections.setdefault(name.casefold(), (name, _path(href)))
        for key, name in self.calendars.items():
            if key not in hrefs and name.casefold() in collections:
                hrefs[key] = collections[name.casefold()][1]
        missing = [name for key, name in self.calendars.items() if key not in hrefs]
        if missing:
            logger.warning(
                "В Яндекс Календаре нет календарей %s. Есть: %s.",
                ", ".join(f"«{name}»" for name in missing),
                ", ".join(f"«{name}»" for name, _ in sorted(collections.values())) or "ни одного",
            )
        return hrefs

    async def _href(self, key: str) -> str:
        async with self._lock:
            if self._hrefs is None or key not in self._hrefs:
                self._hrefs = await self._discover()
        if key not in self._hrefs:
            raise MCPError(f"Календарь «{self.calendars[key]}» не найден.")
        href = self._hrefs[key]
        return href if href.endswith("/") else href + "/"

    async def _resource(self, key: str, event_id: str) -> str:
        href = _decode_id(event_id)
        collection, plain = unquote(await self._href(key)), unquote(href)
        if not plain.startswith(collection) or not plain.endswith(".ics") or "://" in plain or ".." in plain:
            raise CalendarInputError("Неверный event_id. Найди событие через get_calendar_events.")
        return href

    # Операции с событиями -------------------------------------------------------

    async def _list(self, key: str, start: datetime, end: datetime) -> list[Event]:
        body = _QUERY.format(start=_utc(start), end=_utc(end))
        response = await self._request("REPORT", await self._href(key), body=body, depth="1", headers=XML_HEADERS)
        events = []
        for href, prop in _multistatus(response.text):
            if data := prop.findtext("c:calendar-data", "", NS):
                events.extend(parse_events(key, _path(href), data, start, end))
        return events

    async def _fetch(self, key: str, event_id: str) -> Event | None:
        href = await self._resource(key, event_id)
        response = await self._request("GET", href, missing_ok=True)
        if response is None:
            return None
        events = parse_events(key, href, response.text)
        if not events:
            return None
        first = events[0]
        recurring = first.recurring or len(events) > 1
        return Event(key, first.event_id, first.title, first.start, first.end, first.all_day, recurring)

    async def _insert(self, key: str, title: str, start: datetime, end: datetime) -> Event | None:
        name = uuid.uuid4().hex
        href = (await self._href(key)) + f"{name}.ics"
        uid = f"{name}@gigabot"
        await self._request("PUT", href, body=new_event(uid, title, start, end, self._now()),
                            headers={**ICS_HEADERS, "If-None-Match": "*"})
        return Event(key, _encode_id(href), title, start, end, False)

    async def _move(self, event: Event, start: datetime, end: datetime) -> Event | None:
        href = await self._resource(event.calendar, event.event_id)
        response = await self._request("GET", href)
        headers = dict(ICS_HEADERS)
        if etag := response.headers.get("ETag"):
            headers["If-Match"] = etag
        await self._request("PUT", href, body=replace_times(response.text, start, end), headers=headers)
        return Event(event.calendar, event.event_id, event.title, start, end, False)

    async def _remove(self, event: Event) -> None:
        href = await self._resource(event.calendar, event.event_id)
        await self._request("DELETE", href, missing_ok=True)


__all__ = ["YandexCalendarTools", "parse_events", "replace_times"]
