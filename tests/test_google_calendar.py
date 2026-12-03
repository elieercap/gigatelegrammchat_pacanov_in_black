import base64
import json
from datetime import datetime
from unittest import IsolatedAsyncioTestCase, TestCase
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from gigatelegrammchat_pacanov_in_black.calendar_mcp import MCPError
from gigatelegrammchat_pacanov_in_black.google_calendar import (
    GoogleCalendarTools,
    load_service_account,
)

TZ = ZoneInfo("Asia/Yakutsk")
NOW = datetime(2026, 12, 3, 9, 0, tzinfo=TZ)  # четверг
WORK_ID = "work-calendar@group.calendar.google.com"
FAMILY_ID = "family-calendar@group.calendar.google.com"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ACCOUNT = {
    "type": "service_account",
    "client_email": "gigabot@demo-project.iam.gserviceaccount.com",
    "private_key_id": "key-1",
    "token_uri": "https://oauth2.googleapis.com/token",
    "private_key": KEY.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode(),
}


def timed(event_id: str, title: str, start: str, end: str) -> dict:
    return {"id": event_id, "summary": title, "start": {"dateTime": start}, "end": {"dateTime": end}}


class FakeResponse:
    def __init__(self, status_code: int, payload: object = None):
        self.status_code = status_code
        self._payload = payload

    def json(self) -> object:
        return self._payload


class FakeGoogle:
    """Минимальная имитация OAuth и Calendar API Google."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.events: dict[str, list[dict]] = {WORK_ID: [], FAMILY_ID: []}
        self.failing: set[str] = set()

    async def request(self, method: str, url: str, **kwargs) -> FakeResponse:
        self.calls.append((method, url, kwargs))
        if url == "https://oauth2.googleapis.com/token":
            return FakeResponse(200, {"access_token": "token-1", "expires_in": 3600})
        assert kwargs["headers"]["Authorization"] == "Bearer token-1"
        path = url.removeprefix("https://www.googleapis.com/calendar/v3/calendars/")
        calendar, _, rest = path.partition("/events")
        calendar = unquote(calendar)
        if calendar in self.failing:
            return FakeResponse(403, {"error": "forbidden"})
        event_id = unquote(rest.lstrip("/"))
        if method == "GET" and not event_id:
            return FakeResponse(200, {"items": self.events[calendar]})
        if method == "POST":
            body = kwargs["json"]
            return FakeResponse(200, {"id": "new-1", **body})
        found = next((item for item in self.events[calendar] if item["id"] == event_id), None)
        if found is None:
            return FakeResponse(404, {"error": "not found"})
        if method == "GET":
            return FakeResponse(200, found)
        if method == "PATCH":
            return FakeResponse(200, {**found, **kwargs["json"]})
        if method == "DELETE":
            return FakeResponse(204)
        raise AssertionError(f"Неожиданный запрос {method} {url}")

    def requests(self, method: str) -> list[tuple[str, str, dict]]:
        return [call for call in self.calls if call[0] == method]


class GoogleCalendarTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.google = FakeGoogle()
        self.tools = GoogleCalendarTools(
            ACCOUNT, {"work": WORK_ID, "family": FAMILY_ID}, self.google, now=lambda: NOW
        )
        self.google.events[WORK_ID] = [
            timed("w2", "Ревью кода", "2026-12-03T17:00:00+09:00", "2026-12-03T18:00:00+09:00"),
            timed("w1", "Созвон с командой", "2026-12-03T10:00:00+09:00", "2026-12-03T11:00:00+09:00"),
        ]
        self.google.events[FAMILY_ID] = [
            timed("f1", "Ужин с семьёй", "2026-12-03T09:30:00Z", "2026-12-03T11:00:00Z"),
            {"id": "f2", "summary": "День рождения мамы",
             "start": {"date": "2026-12-03"}, "end": {"date": "2026-12-04"}},
            {**timed("f3", "Отменено", "2026-12-03T12:00:00+09:00", "2026-12-03T13:00:00+09:00"),
             "status": "cancelled"},
            timed("f4", "Врач", "2026-12-04T15:00:00+09:00", "2026-12-04T16:30:00+09:00"),
        ]

    async def test_events_from_both_calendars_are_merged_sorted_and_labelled(self) -> None:
        result = await self.tools.call_tool("get_calendar_events", {"date": "today"})
        data = result["structuredContent"]
        self.assertEqual(
            [(event["calendar"], event["title"], event["when"]) for event in data["events"]],
            [
                ("[Семья]", "День рождения мамы", "чт 03.12, весь день"),
                ("[Работа]", "Созвон с командой", "чт 03.12 10:00–11:00"),
                ("[Работа]", "Ревью кода", "чт 03.12 17:00–18:00"),
                ("[Семья]", "Ужин с семьёй", "чт 03.12 18:30–20:00"),
                ("[Семья]", "Врач", "пт 04.12 15:00–16:30"),
            ],
        )
        self.assertEqual(data["events"][1]["event_id"], "work:w1")
        self.assertEqual(data["period"], "сегодня: чт 03.12")
        self.assertNotIn("errors", data)
        listed = self.google.requests("GET")
        self.assertEqual(len(listed), 2)
        params = listed[0][2]["params"]
        self.assertEqual(params["timeMin"], "2026-12-03T00:00:00+09:00")
        self.assertEqual(params["timeMax"], "2026-12-04T00:00:00+09:00")
        self.assertEqual(params["singleEvents"], "true")
        self.assertEqual(len(self.google.requests("POST")), 1, "токен кэшируется")

    async def test_jwt_assertion_is_signed_by_service_account_key(self) -> None:
        await self.tools.call_tool("get_calendar_events", {"date": "today"})
        assertion = self.google.requests("POST")[0][2]["data"]["assertion"]
        header, claims, signature = assertion.split(".")

        def decode(part: str) -> bytes:
            return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))

        KEY.public_key().verify(
            decode(signature), f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256()
        )
        payload = json.loads(decode(claims))
        self.assertEqual(payload["iss"], ACCOUNT["client_email"])
        self.assertEqual(payload["aud"], ACCOUNT["token_uri"])
        self.assertEqual(payload["scope"], "https://www.googleapis.com/auth/calendar.events")
        self.assertEqual(json.loads(decode(header))["kid"], "key-1")

    async def test_single_calendar_and_week_range(self) -> None:
        result = await self.tools.call_tool(
            "get_calendar_events", {"date": "week", "calendars": ["family"]}
        )
        data = result["structuredContent"]
        self.assertEqual(data["calendars"], ["Семья"])
        self.assertTrue(all(event["calendar"] == "[Семья]" for event in data["events"]))
        listed = self.google.requests("GET")
        self.assertEqual(len(listed), 1)
        self.assertIn("family-calendar", unquote(listed[0][1]))
        self.assertEqual(listed[0][2]["params"]["timeMax"], "2026-12-10T00:00:00+09:00")
        self.assertEqual(data["period"], "неделя: чт 03.12 – ср 09.12")

    async def test_one_failing_calendar_is_reported_and_both_failing_raise(self) -> None:
        self.google.failing.add(WORK_ID)
        data = (await self.tools.call_tool("get_calendar_events", {"date": "today"}))["structuredContent"]
        self.assertEqual(data["errors"], ["Календарь Работа сейчас недоступен."])
        self.assertTrue(data["events"])
        self.assertTrue(all(event["calendar"] == "[Семья]" for event in data["events"]))
        self.google.failing.add(FAMILY_ID)
        with self.assertRaises(MCPError):
            await self.tools.call_tool("get_calendar_events", {"date": "today"})

    async def test_create_event_preview_and_request(self) -> None:
        arguments = {"calendar": "family", "title": "Встреча с врачом", "date": "2026-12-04", "start_time": "15:00"}
        ok, preview = await self.tools.prepare("create_calendar_event", arguments)
        self.assertTrue(ok)
        self.assertEqual(
            preview, "Создать событие в семейном календаре?\n\n«Встреча с врачом»\nпт 04.12 15:00–16:00"
        )
        self.assertFalse(self.google.requests("POST"), "подготовка не обращается к Google")

        result = await self.tools.call_tool("create_calendar_event", arguments)
        created = [call for call in self.google.requests("POST") if "/events" in call[1]]
        self.assertEqual(len(created), 1)
        self.assertIn("family-calendar", unquote(created[0][1]))
        body = created[0][2]["json"]
        self.assertEqual(body["summary"], "Встреча с врачом")
        self.assertEqual(body["start"], {"dateTime": "2026-12-04T15:00:00+09:00", "timeZone": "Asia/Yakutsk"})
        self.assertEqual(body["end"]["dateTime"], "2026-12-04T16:00:00+09:00")
        self.assertEqual(
            result["structuredContent"]["message"],
            "Событие создано: [Семья] «Встреча с врачом», пт 04.12 15:00–16:00.",
        )

    async def test_invalid_or_past_time_is_rejected_before_confirmation(self) -> None:
        cases = {
            "прошло": {"calendar": "work", "title": "Старое", "date": "2026-12-02", "start_time": "10:00"},
            "Выбери календарь": {"calendar": "home", "title": "X", "date": "2026-12-04", "start_time": "10:00"},
            "Укажи дату": {"calendar": "work", "title": "X", "date": "2026-02-30", "start_time": "10:00"},
        }
        for expected, arguments in cases.items():
            with self.subTest(expected=expected):
                ok, message = await self.tools.prepare("create_calendar_event", arguments)
                self.assertFalse(ok)
                self.assertIn(expected, message)
        self.assertFalse(self.google.calls)

    async def test_reschedule_keeps_duration_and_cancel_deletes(self) -> None:
        arguments = {"event_id": "family:f4", "date": "2026-12-05", "start_time": "11:00"}
        ok, preview = await self.tools.prepare("reschedule_calendar_event", arguments)
        self.assertTrue(ok)
        self.assertEqual(
            preview,
            "Перенести событие [Семья] «Врач»?\n\nБыло: пт 04.12 15:00–16:30\nСтанет: сб 05.12 11:00–12:30",
        )
        result = await self.tools.call_tool("reschedule_calendar_event", arguments)
        patch = self.google.requests("PATCH")[0][2]["json"]
        self.assertEqual(patch["start"]["dateTime"], "2026-12-05T11:00:00+09:00")
        self.assertEqual(patch["end"]["dateTime"], "2026-12-05T12:30:00+09:00")
        self.assertIn("Событие перенесено", result["structuredContent"]["message"])

        ok, preview = await self.tools.prepare("cancel_calendar_event", {"event_id": "work:w1"})
        self.assertTrue(ok)
        self.assertEqual(preview, "Отменить событие [Работа] «Созвон с командой»?\n\nчт 03.12 10:00–11:00")
        await self.tools.call_tool("cancel_calendar_event", {"event_id": "work:w1"})
        deleted = self.google.requests("DELETE")
        self.assertEqual(len(deleted), 1)
        self.assertTrue(deleted[0][1].endswith("/events/w1"))

    async def test_unknown_event_is_reported_to_model(self) -> None:
        ok, message = await self.tools.prepare("cancel_calendar_event", {"event_id": "work:missing"})
        self.assertFalse(ok)
        self.assertIn("не найдено", message)
        ok, message = await self.tools.prepare("cancel_calendar_event", {"event_id": "home:w1"})
        self.assertFalse(ok)
        self.assertIn("event_id", message)

    async def test_tool_list_contains_four_calendar_tools(self) -> None:
        names = [tool["name"] for tool in await self.tools.list_tools()]
        self.assertEqual(
            names,
            ["get_calendar_events", "create_calendar_event", "reschedule_calendar_event", "cancel_calendar_event"],
        )


class ServiceAccountTests(TestCase):
    def test_accepts_raw_json_and_base64(self) -> None:
        raw = json.dumps(ACCOUNT)
        self.assertEqual(load_service_account(raw)["client_email"], ACCOUNT["client_email"])
        encoded = base64.b64encode(raw.encode()).decode()
        self.assertEqual(load_service_account(encoded)["client_email"], ACCOUNT["client_email"])

    def test_rejects_wrong_key(self) -> None:
        for value in ("", "не base64 !!!", json.dumps({"type": "authorized_user"})):
            with self.subTest(value=value[:20]), self.assertRaises(ValueError):
                load_service_account(value)
