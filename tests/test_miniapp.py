import hashlib
import hmac
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import httpx

from gigatelegrammchat_pacanov_in_black.conversation import ConversationService
from gigatelegrammchat_pacanov_in_black.core import CoreRuntime, create_app
from gigatelegrammchat_pacanov_in_black.miniapp import verify_init_data

TOKEN = "123456:TEST-token"
OWNER, GUEST = 101, 202


def init_data(user_id: int, *, token: str = TOKEN, auth_date: int | None = None, **extra: str) -> str:
    """initData, подписанная по алгоритму Telegram."""
    fields = {
        "auth_date": str(int(time()) if auth_date is None else auth_date),
        "query_id": "AAH-test",
        "user": json.dumps({"id": user_id, "first_name": "Эллэй"}, ensure_ascii=False),
        **extra,
    }
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class InitDataTests(TestCase):
    def test_valid_signature_returns_user(self) -> None:
        user = verify_init_data(init_data(OWNER, signature="abc"), TOKEN)
        self.assertEqual(user["id"], OWNER)

    def test_forged_expired_or_foreign_data_is_rejected(self) -> None:
        valid = init_data(OWNER)
        forged = valid.replace(str(OWNER), str(GUEST))
        self.assertIsNone(verify_init_data(forged, TOKEN), "подменённый пользователь")
        self.assertIsNone(verify_init_data(init_data(OWNER, token="999:OTHER"), TOKEN), "чужой бот")
        self.assertIsNone(verify_init_data(init_data(OWNER, auth_date=int(time()) - 2 * 86400), TOKEN))
        self.assertIsNone(verify_init_data(valid.split("&hash=")[0], TOKEN), "без подписи")
        self.assertIsNone(verify_init_data("", TOKEN))
        self.assertIsNone(verify_init_data(valid, ""), "токен не настроен")


class FakeCalendar:
    async def get_events(self, period: str) -> dict:
        return {
            "period": "сегодня: чт 03.12",
            "calendars": ["Работа", "Семья"],
            "events": [{"calendar": "[Работа]", "title": "Созвон", "when": "чт 03.12 10:00–11:00",
                        "event_id": "work:w1"}],
            "requested": period,
        }


class MiniAppApiTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.runtime = CoreRuntime(directory / ".env", directory / "test.sqlite3")
        self.runtime.repository.initialize()
        self.runtime.alarm_store.initialize()
        self.runtime.telegram_token = TOKEN
        self.mail = AsyncMock(return_value={
            "unread_total": 3, "shown": 2,
            "emails": [
                {"from": "Иван Петров", "subject": "Отчёт за неделю", "date": "чт 03.12 18:40", "snippet": "x" * 300},
                {"from": "Школа", "subject": "Собрание", "date": "чт 03.12 09:15", "snippet": ""},
            ],
        })
        self.runtime.conversation = ConversationService(
            SimpleNamespace(calendar=FakeCalendar(), unread_overview=self.mail), self.runtime.repository, OWNER,
            alarms=self.runtime.alarm_store,
        )
        app = create_app(self.runtime, "test-password", AsyncMock())
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1")
        )

    async def post(self, path: str, body: dict | None = None, user_id: int = OWNER) -> httpx.Response:
        return await self.client.post(path, json=body or {}, headers={"X-Telegram-Init-Data": init_data(user_id)})

    async def test_page_and_assets_use_telegram_csp_while_admin_keeps_strict_csp(self) -> None:
        page = await self.client.get("/app")
        self.assertEqual(page.status_code, 200)
        self.assertIn("telegram-web-app.js", page.text)
        csp = page.headers["Content-Security-Policy"]
        self.assertIn("https://telegram.org", csp)
        self.assertIn("frame-ancestors https://web.telegram.org", csp)
        script = await self.client.get("/app/app.js")
        self.assertEqual(script.status_code, 200)
        self.assertIn("javascript", script.headers["content-type"])
        self.assertEqual((await self.client.get("/app/settings.py")).status_code, 404)
        health = await self.client.get("/healthz")
        self.assertIn("frame-ancestors 'none'", health.headers["Content-Security-Policy"])

    async def test_state_requires_valid_telegram_signature(self) -> None:
        response = await self.client.post("/api/webapp/state", json={})
        self.assertEqual(response.status_code, 401)
        forged = init_data(OWNER).replace(str(OWNER), str(GUEST))
        response = await self.client.post("/api/webapp/state", json={}, headers={"X-Telegram-Init-Data": forged})
        self.assertEqual(response.status_code, 401)

    async def test_owner_sees_day_and_guest_sees_no_calendar(self) -> None:
        await self.runtime.conversation.lists.add("todo", OWNER, ["Позвонить маме"])
        self.runtime.alarm_store.add_alarm(OWNER, OWNER, time() + 600, "Чайник")
        data = (await self.post("/api/webapp/state", {"period": "tomorrow"})).json()
        self.assertEqual(data["calendar"]["status"], "ok")
        self.assertEqual(data["calendar"]["requested"], "tomorrow")
        self.assertEqual(data["calendar"]["events"][0]["title"], "Созвон")
        self.assertEqual([item["title"] for item in data["todo"]], ["Позвонить маме"])
        self.assertEqual(data["shopping"], [])
        self.assertEqual([alarm["text"] for alarm in data["alarms"]], ["Чайник"])

        guest = (await self.post("/api/webapp/state", user_id=GUEST)).json()
        self.assertEqual(guest["calendar"], {"status": "no_access"})
        self.assertEqual(guest["todo"], [], "списки у каждого свои")

    async def test_add_toggle_and_foreign_items(self) -> None:
        added = (await self.post("/api/webapp/lists/shopping", {"title": "Молоко"})).json()["items"]
        self.assertEqual([(item["title"], item["done"]) for item in added], [("Молоко", False)])
        item_id = added[0]["id"]
        done = (await self.post(f"/api/webapp/lists/shopping/{item_id}", {"done": True})).json()["items"]
        self.assertTrue(done[0]["done"])
        foreign = await self.post(f"/api/webapp/lists/shopping/{item_id}", {"done": False}, user_id=GUEST)
        self.assertEqual(foreign.status_code, 404)
        self.assertEqual((await self.post("/api/webapp/lists/shopping", {"title": ""})).status_code, 422)
        self.assertEqual((await self.post("/api/webapp/lists/notes", {"title": "x"})).status_code, 422)

    async def test_cancel_only_own_alarm(self) -> None:
        alarm_id = self.runtime.alarm_store.add_alarm(OWNER, OWNER, time() + 600, "Встать")
        self.assertEqual((await self.post(f"/api/webapp/alarms/{alarm_id}/cancel", user_id=GUEST)).status_code, 404)
        response = await self.post(f"/api/webapp/alarms/{alarm_id}/cancel")
        self.assertEqual(response.json(), {"alarms": []})

    async def test_mail_only_with_access_and_errors_do_not_break(self) -> None:
        data = (await self.post("/api/webapp/mail")).json()
        self.assertEqual((data["status"], data["unread_total"], data["estimate"]), ("ok", 3, False))
        self.assertEqual([item["subject"] for item in data["emails"]], ["Отчёт за неделю", "Собрание"])
        self.assertEqual(len(data["emails"][0]["snippet"]), 140, "в приложение — только начало письма")
        self.mail.assert_awaited_with(5)
        self.assertEqual((await self.post("/api/webapp/mail", user_id=GUEST)).json(), {"status": "no_access"})
        self.assertEqual((await self.client.post("/api/webapp/mail", json={})).status_code, 401)
        self.mail.side_effect = RuntimeError("IMAP down")
        self.assertEqual((await self.post("/api/webapp/mail")).json(), {"status": "unavailable"})
        self.mail.side_effect = None
        self.mail.return_value = None
        self.assertEqual((await self.post("/api/webapp/mail")).json(), {"status": "not_configured"})
        page = await self.client.get("/app")
        self.assertIn('id="mail"', page.text)

    async def test_unconfigured_core_answers_503(self) -> None:
        self.runtime.conversation = None
        self.assertEqual((await self.post("/api/webapp/state")).status_code, 503)
