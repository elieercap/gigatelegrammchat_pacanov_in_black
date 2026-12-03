import base64
from datetime import datetime, timedelta
from unittest import IsolatedAsyncioTestCase, TestCase
from urllib.parse import unquote
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from gigatelegrammchat_pacanov_in_black.calendar_mcp import MCPError
from gigatelegrammchat_pacanov_in_black.yandex_calendar import YandexCalendarTools, parse_events, replace_times

TZ = ZoneInfo("Asia/Yakutsk")
NOW = datetime(2026, 12, 3, 9, 0, tzinfo=TZ)  # четверг
BASE = "https://caldav.yandex.ru/"
PRINCIPAL = "/principals/users/demo%40yandex.ru/"
HOME = "/calendars/demo%40yandex.ru/"
WORK = HOME + "events-101/"
FAMILY = HOME + "events-202/"
OTHER = HOME + "events-303/"
AUTH = "Basic " + base64.b64encode("demo@yandex.ru:app-password".encode()).decode()


def ics(*lines: str) -> str:
    return "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", *lines, "END:VCALENDAR", ""])


def event(*lines: str) -> str:
    return ics("BEGIN:VEVENT", *lines, "END:VEVENT")


WORK_EVENTS = {
    "standup.ics": event(
        "UID:standup", "SUMMARY:Планёрка", "DTSTART;TZID=Asia/Yakutsk:20261102T100000",
        "DTEND;TZID=Asia/Yakutsk:20261102T101500", "RRULE:FREQ=WEEKLY;BYDAY=MO,TH",
        "EXDATE;TZID=Asia/Yakutsk:20261126T100000",
    ),
    "moscow.ics": event(
        "UID:moscow", "SUMMARY:Созвон с клиентом\\, ",
        " Москва", "DTSTART;TZID=Europe/Moscow:20261203T100000", "DTEND;TZID=Europe/Moscow:20261203T110000",
    ),
    "cancelled.ics": event(
        "UID:cancelled", "SUMMARY:Отменено", "STATUS:CANCELLED",
        "DTSTART;TZID=Asia/Yakutsk:20261203T120000", "DTEND;TZID=Asia/Yakutsk:20261203T130000",
    ),
    "tomorrow.ics": event(
        "UID:tomorrow", "SUMMARY:Завтра", "DTSTART:20261204T000000Z", "DTEND:20261204T010000Z",
    ),
    "skipped.ics": event(
        "UID:skipped", "SUMMARY:Пропущенная встреча", "DTSTART;TZID=Asia/Yakutsk:20261105T150000",
        "DURATION:PT1H", "RRULE:FREQ=WEEKLY", "EXDATE;TZID=Asia/Yakutsk:20261203T150000",
    ),
}
FAMILY_EVENTS = {
    "birthday.ics": event(
        "UID:birthday", "SUMMARY:День рождения мамы", "DTSTART;VALUE=DATE:20261203", "DTEND;VALUE=DATE:20261204",
    ),
    "meeting.ics": event(
        "UID:meeting", "SUMMARY:Родительское собрание", "DTSTART;TZID=Asia/Yakutsk:20260903T180000",
        "DTEND;TZID=Asia/Yakutsk:20260903T190000", "RRULE:FREQ=MONTHLY;BYDAY=1TH;COUNT=10",
    ),
    "dinner.ics": event(
        "UID:dinner", "SUMMARY:Ужин", "DESCRIPTION:Заказать столик", "SEQUENCE:2",
        "DTSTART:20261203T100000Z", "DURATION:PT2H",
        "BEGIN:VALARM", "TRIGGER:-PT30M", "ACTION:DISPLAY", "DESCRIPTION:Скоро ужин", "END:VALARM",
    ),
}


class FakeResponse:
    def __init__(self, status_code: int, text: str = "", headers: dict | None = None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}


def multistatus(*responses: str) -> str:
    return '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">' + "".join(
        responses
    ) + "</d:multistatus>"


def response(href: str, prop: str) -> str:
    return (
        f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>{prop}</d:prop>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
    )


class FakeCalDAV:
    """Минимальный сервер CalDAV Яндекса: обнаружение, REPORT без фильтрации, GET/PUT/DELETE."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.password_ok = True
        self.names = {WORK: "Работа", FAMILY: "семья", OTHER: "Мои события"}
        self.store: dict[str, tuple[str, str]] = {}
        for collection, events in ((WORK, WORK_EVENTS), (FAMILY, FAMILY_EVENTS)):
            for name, text in events.items():
                self.put(collection + name, text)

    def put(self, href: str, text: str) -> None:
        version = len(self.calls) + len(self.store) + 1
        self.store[href] = (text, f'"etag-{version}"')

    def requests(self, method: str) -> list[tuple[str, str, dict]]:
        return [call for call in self.calls if call[0] == method]

    async def request(self, method: str, url: str, **kwargs) -> FakeResponse:
        self.calls.append((method, url, kwargs))
        headers = kwargs["headers"]
        if not self.password_ok or headers.get("Authorization") != AUTH:
            return FakeResponse(401)
        assert url.startswith(BASE)
        path = "/" + url.removeprefix(BASE)
        body = (kwargs.get("content") or b"").decode()
        if method == "PROPFIND" and path == "/":
            return FakeResponse(207, multistatus(response(
                "/", f"<d:current-user-principal><d:href>{PRINCIPAL}</d:href></d:current-user-principal>"
            )))
        if method == "PROPFIND" and path == PRINCIPAL:
            return FakeResponse(207, multistatus(response(
                PRINCIPAL, f"<c:calendar-home-set><d:href>{BASE.rstrip('/')}{HOME}</d:href></c:calendar-home-set>"
            )))
        if method == "PROPFIND" and path == HOME:
            assert headers["Depth"] == "1"
            items = [response(HOME, "<d:resourcetype><d:collection/></d:resourcetype>")]
            items += [
                response(href, f"<d:displayname>{name}</d:displayname>"
                               "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>")
                for href, name in self.names.items()
            ]
            return FakeResponse(207, multistatus(*items))
        if method == "REPORT":
            assert headers["Depth"] == "1" and "time-range" in body
            return FakeResponse(207, multistatus(*(
                response(href, f"<d:getetag>{etag}</d:getetag><c:calendar-data>{escape(text)}</c:calendar-data>")
                for href, (text, etag) in self.store.items() if href.startswith(path)
            )))
        found = self.store.get(unquote(path)) or self.store.get(path)
        key = unquote(path) if unquote(path) in self.store else path
        if method == "GET":
            return FakeResponse(200, found[0], {"ETag": found[1]}) if found else FakeResponse(404)
        if method == "PUT":
            if headers.get("If-None-Match") == "*" and found:
                return FakeResponse(412)
            if "If-Match" in headers and (not found or found[1] != headers["If-Match"]):
                return FakeResponse(412)
            self.put(key, body)
            return FakeResponse(201 if not found else 204)
        if method == "DELETE":
            return FakeResponse(204) if self.store.pop(key, None) else FakeResponse(404)
        raise AssertionError(f"Неожиданный запрос {method} {url}")


class YandexCalendarTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.server = FakeCalDAV()
        self.tools = YandexCalendarTools.from_settings(
            {"YANDEX_CALDAV_USER": "demo@yandex.ru", "YANDEX_CALDAV_PASSWORD": "app-password"}, self.server
        )
        self.tools._now = lambda: NOW

    async def today(self) -> dict:
        return (await self.tools.call_tool("get_calendar_events", {"date": "today"}))["structuredContent"]

    async def find(self, title: str) -> str:
        return next(item["event_id"] for item in (await self.today())["events"] if item["title"] == title)

    async def test_events_are_merged_sorted_expanded_and_labelled(self) -> None:
        data = await self.today()
        self.assertEqual(
            [(item["calendar"], item["title"], item["when"]) for item in data["events"]],
            [
                ("[Семья]", "День рождения мамы", "чт 03.12, весь день"),
                ("[Работа]", "Планёрка", "чт 03.12 10:00–10:15"),
                ("[Работа]", "Созвон с клиентом, Москва", "чт 03.12 16:00–17:00"),
                ("[Семья]", "Родительское собрание", "чт 03.12 18:00–19:00"),
                ("[Семья]", "Ужин", "чт 03.12 19:00–21:00"),
            ],
        )
        self.assertNotIn("errors", data)
        report = self.server.requests("REPORT")[0][2]["content"].decode()
        self.assertIn('start="20261202T150000Z" end="20261203T150000Z"', report)

    async def test_calendars_are_found_by_name_once(self) -> None:
        await self.today()
        await self.today()
        self.assertEqual(len(self.server.requests("PROPFIND")), 3, "обнаружение кэшируется")
        reports = sorted(unquote(call[1]) for call in self.server.requests("REPORT"))
        self.assertEqual(reports, sorted([unquote(BASE.rstrip("/") + WORK), unquote(BASE.rstrip("/") + FAMILY)] * 2))

    async def test_missing_calendar_is_reported_and_others_still_work(self) -> None:
        self.server.names.pop(FAMILY)
        with self.assertLogs("gigatelegrammchat_pacanov_in_black.yandex_calendar", "WARNING") as logs:
            data = await self.today()
        self.assertEqual(data["errors"], ["Календарь Семья сейчас недоступен."])
        self.assertTrue(all(item["calendar"] == "[Работа]" for item in data["events"]))
        self.assertIn("«Мои события»", "\n".join(logs.output))

    async def test_wrong_password_raises(self) -> None:
        self.server.password_ok = False
        with self.assertLogs("gigatelegrammchat_pacanov_in_black.yandex_calendar", "WARNING") as logs:
            with self.assertRaises(MCPError):
                await self.today()
        self.assertIn("пароль приложения", "\n".join(logs.output))

    async def test_create_event(self) -> None:
        arguments = {"calendar": "work", "title": "Ревью; итоги, план", "date": "2026-12-04", "start_time": "15:00"}
        ok, preview = await self.tools.prepare("create_calendar_event", arguments)
        self.assertTrue(ok)
        self.assertEqual(preview, "Создать событие в рабочем календаре?\n\n«Ревью; итоги, план»\nпт 04.12 15:00–16:00")
        result = await self.tools.call_tool("create_calendar_event", arguments)
        self.assertEqual(
            result["structuredContent"]["message"], "Событие создано: [Работа] «Ревью; итоги, план», пт 04.12 15:00–16:00."
        )
        method, url, kwargs = self.server.requests("PUT")[0]
        self.assertTrue(unquote(url).startswith(unquote(BASE.rstrip("/") + WORK)))
        self.assertEqual(kwargs["headers"]["If-None-Match"], "*")
        body = kwargs["content"].decode()
        self.assertIn("SUMMARY:Ревью\\; итоги\\, план\r\n", body)
        self.assertIn("DTSTART:20261204T060000Z\r\nDTEND:20261204T070000Z", body)
        week = (await self.tools.call_tool("get_calendar_events", {"date": "2026-12-04"}))["structuredContent"]
        created = [item for item in week["events"] if item["title"] == "Ревью; итоги, план"]
        self.assertEqual(created[0]["event_id"], result["structuredContent"]["event_id"])

    async def test_reschedule_keeps_other_fields(self) -> None:
        event_id = await self.find("Ужин")
        arguments = {"event_id": event_id, "date": "2026-12-03", "start_time": "20:00"}
        ok, preview = await self.tools.prepare("reschedule_calendar_event", arguments)
        self.assertTrue(ok)
        self.assertIn("Было: чт 03.12 19:00–21:00\nСтанет: чт 03.12 20:00–22:00", preview)
        result = await self.tools.call_tool("reschedule_calendar_event", arguments)
        self.assertIn("Событие перенесено: [Семья] «Ужин», чт 03.12 20:00–22:00.", result["structuredContent"]["message"])
        put = self.server.requests("PUT")[0][2]
        self.assertTrue(put["headers"]["If-Match"].startswith('"etag-'))
        stored = self.server.store[FAMILY + "dinner.ics"][0]
        self.assertIn("DTSTART:20261203T110000Z\r\nDTEND:20261203T130000Z", stored)
        self.assertNotIn("DURATION", stored)
        self.assertIn("SEQUENCE:3", stored)
        self.assertIn("DESCRIPTION:Заказать столик", stored)
        self.assertIn("TRIGGER:-PT30M", stored)

    async def test_cancel_event(self) -> None:
        event_id = await self.find("Созвон с клиентом, Москва")
        result = await self.tools.call_tool("cancel_calendar_event", {"event_id": event_id})
        self.assertEqual(
            result["structuredContent"]["message"],
            "Событие отменено: [Работа] «Созвон с клиентом, Москва», чт 03.12 16:00–17:00.",
        )
        self.assertNotIn(WORK + "moscow.ics", self.server.store)

    async def test_recurring_and_foreign_events_are_refused(self) -> None:
        recurring = await self.find("Планёрка")
        result = await self.tools.call_tool("cancel_calendar_event", {"event_id": recurring})
        self.assertTrue(result["isError"])
        self.assertIn("повторяющееся", result["content"][0]["text"])
        self.assertIn(WORK + "standup.ics", self.server.store)

        foreign = "work:" + base64.urlsafe_b64encode(f"{FAMILY}dinner.ics".encode()).decode().rstrip("=")
        traversal = "work:" + base64.urlsafe_b64encode(f"{WORK}../events-202/dinner.ics".encode()).decode().rstrip("=")
        for event_id in (foreign, traversal, "work:bm90LWEtcGF0aA"):
            with self.subTest(event_id=event_id):
                result = await self.tools.call_tool("cancel_calendar_event", {"event_id": event_id})
                self.assertIn("Неверный event_id", result["content"][0]["text"])
        self.assertFalse(self.server.requests("DELETE"))

    async def test_upcoming_for_reminders(self) -> None:
        events = await self.tools.upcoming(NOW, NOW + timedelta(hours=2))
        self.assertEqual([item.title for item in events], ["День рождения мамы", "Планёрка"])


class YandexSettingsTests(TestCase):
    def test_login_and_app_password_are_required(self) -> None:
        for values in ({"YANDEX_CALDAV_USER": "demo"}, {"YANDEX_CALDAV_PASSWORD": "x"}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                YandexCalendarTools.from_settings(values, FakeCalDAV())

    def test_custom_names(self) -> None:
        tools = YandexCalendarTools.from_settings({
            "YANDEX_CALDAV_USER": "demo", "YANDEX_CALDAV_PASSWORD": "x",
            "YANDEX_CALENDAR_WORK": "Офис", "YANDEX_CALENDAR_FAMILY": "Дом",
        }, FakeCalDAV())
        self.assertEqual(tools.calendars, {"work": "Офис", "family": "Дом"})


class RecurrenceTests(TestCase):
    start = datetime(2026, 12, 1, tzinfo=TZ)
    end = datetime(2027, 1, 1, tzinfo=TZ)

    def days(self, *lines: str) -> list[int]:
        text = event("SUMMARY:X", "DTSTART;TZID=Asia/Yakutsk:20261102T090000", "DURATION:PT1H", *lines)
        return [item.start.day for item in parse_events("work", "/x.ics", text, self.start, self.end)]

    def test_rules(self) -> None:
        self.assertEqual(self.days("RRULE:FREQ=DAILY;INTERVAL=10"), [2, 12, 22])
        self.assertEqual(self.days("RRULE:FREQ=WEEKLY;BYDAY=TU,FR;UNTIL=20261208T000000Z"), [1, 4, 8], "UNTIL включительно")
        self.assertEqual(self.days("RRULE:FREQ=WEEKLY;COUNT=6"), [7])
        self.assertEqual(self.days("RRULE:FREQ=MONTHLY;BYDAY=-1MO"), [28])
        self.assertEqual(self.days("RRULE:FREQ=MONTHLY"), [2])
        self.assertEqual(self.days("RRULE:FREQ=DAILY;BYDAY=SA,SU;COUNT=10"), [5, 6])
        self.assertEqual(self.days("RRULE:FREQ=MONTHLY;BYSETPOS=1;BYDAY=MO,TU"), [], "сложные правила пропускаются")

    def test_moved_instance_replaces_original(self) -> None:
        text = ics(
            "BEGIN:VEVENT", "UID:a", "SUMMARY:Йога", "DTSTART;TZID=Asia/Yakutsk:20261201T080000",
            "DTEND;TZID=Asia/Yakutsk:20261201T090000", "RRULE:FREQ=DAILY;COUNT=3", "END:VEVENT",
            "BEGIN:VEVENT", "UID:a", "SUMMARY:Йога", "RECURRENCE-ID;TZID=Asia/Yakutsk:20261202T080000",
            "DTSTART;TZID=Asia/Yakutsk:20261202T120000", "DTEND;TZID=Asia/Yakutsk:20261202T130000", "END:VEVENT",
        )
        events = parse_events("family", "/y.ics", text, self.start, self.end)
        self.assertEqual(sorted((item.start.day, item.start.hour) for item in events), [(1, 8), (2, 12), (3, 8)])
        self.assertTrue(all(item.recurring for item in events))

    def test_replace_times_without_event_keeps_text(self) -> None:
        moved = replace_times(event("UID:z", "DTSTART;VALUE=DATE:20261203", "SUMMARY:Весь день"),
                              datetime(2026, 12, 5, 10, tzinfo=TZ), datetime(2026, 12, 5, 11, tzinfo=TZ))
        self.assertIn("DTSTART:20261205T010000Z\r\nDTEND:20261205T020000Z\r\nUID:z", moved)
        self.assertNotIn("VALUE=DATE", moved)
