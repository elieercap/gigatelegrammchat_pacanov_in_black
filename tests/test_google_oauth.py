"""OAuth-возврат Google, подтверждение Telegram и изоляция личной почты."""

import base64
import hashlib
import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
from aiogram import Bot
from aiogram.types import Message, Update

from openai.types.chat import ChatCompletionMessage

from gigatelegrammchat_pacanov_in_black.agent_protocol import GoogleIntegration
from gigatelegrammchat_pacanov_in_black.assistant import AssistantService
from gigatelegrammchat_pacanov_in_black.bot import dp
from gigatelegrammchat_pacanov_in_black.core import CoreRuntime, create_app
from gigatelegrammchat_pacanov_in_black.core_client import CoreClient
from gigatelegrammchat_pacanov_in_black.gmail import READ_SCOPE
from gigatelegrammchat_pacanov_in_black.google_calendar import PERSONAL_EVENTS_SCOPE, TZ
from gigatelegrammchat_pacanov_in_black.mail_imap import ImapMailTools


class GoogleOAuthTests(IsolatedAsyncioTestCase):
    user_id = 123
    guest_id = 456
    bot_username = "AssistantTestBot"

    async def asyncSetUp(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.runtime = CoreRuntime(directory / ".env")
        self.runtime.repository.initialize()
        self.google = self.enterContext(patch.object(self, "google_response", wraps=self.google_response))
        self.runtime.model_client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.MockTransport(self.google),
        ))
        self.runtime.configure_assistant({
            "LLM_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "model-key",
            "GMAIL_OAUTH_CLIENT_ID": "gmail-client", "GMAIL_OAUTH_CLIENT_SECRET": "gmail-secret",
            "GMAIL_OAUTH_REDIRECT_URI": "https://bot.example/auth/google",
        })
        app = create_app(self.runtime, "admin", AsyncMock())
        self.http = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
            headers={"Authorization": f"Bearer {self.runtime.bot_token}"},
        ))
        with patch("gigatelegrammchat_pacanov_in_black.core_client.httpx.AsyncClient", return_value=self.http):
            self.core = CoreClient("http://localhost/api/assistant", self.runtime.bot_token)

    def google_response(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            form = parse_qs(request.content.decode())
            if form["grant_type"] == ["authorization_code"]:
                self.verifier = form["code_verifier"][0]
                self.assertEqual(form["redirect_uri"], ["https://bot.example/auth/google"])
                calendar = form["code"] == ["calendar-code"]
                return httpx.Response(200, json={
                    "scope": PERSONAL_EVENTS_SCOPE if calendar else READ_SCOPE,
                    "refresh_token": "calendar-refresh-token" if calendar else "private-refresh-token",
                })
            if form["refresh_token"] == ["calendar-refresh-token"]:
                return httpx.Response(200, json={"access_token": "calendar-access-token", "expires_in": 3600})
            self.assertEqual(form["refresh_token"], ["private-refresh-token"])
            return httpx.Response(200, json={"access_token": "test-access-token"})
        if request.url.host == "www.googleapis.com":
            self.assertEqual(request.headers["Authorization"], "Bearer calendar-access-token")
            self.assertEqual(request.url.path, "/calendar/v3/calendars/primary/events")
            if request.method == "POST":
                return httpx.Response(200, json={"id": "personal-event", **json.loads(request.content)})
            start = datetime.fromisoformat(request.url.params["timeMin"]) + timedelta(minutes=10)
            end = start + timedelta(hours=1)
            event = {"id": "personal-event", "summary": "Личная встреча", "start": {"dateTime": start.isoformat()},
                     "end": {"dateTime": end.isoformat()}}
            return httpx.Response(200, json={"items": [event]})
        self.assertEqual(request.url.host, "gmail.googleapis.com")
        self.assertEqual(request.headers["Authorization"], "Bearer test-access-token")
        return httpx.Response(200, json={"messages": []})

    async def begin(self, integration: GoogleIntegration = "gmail") -> dict[str, list[str]]:
        _, url = await self.core.begin_google(self.user_id, self.user_id, integration, self.bot_username)
        self.assertIsNotNone(url)
        return parse_qs(urlsplit(url).query)

    async def test_gmail_access_requires_single_use_confirmation_by_the_requesting_user(self) -> None:
        params = await self.begin()
        self.assertEqual(params["scope"], [READ_SCOPE])
        state = params["state"][0]
        invalid = await self.http.get("/auth/google", params={"state": "x" * 43, "code": "auth-code"})
        self.assertEqual(invalid.status_code, 400)
        self.google.assert_not_called()

        response = await self.http.get("/auth/google", params={"state": state, "code": "auth-code"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        telegram_url = urlsplit(response.headers["Location"])
        self.assertEqual(telegram_url.netloc, "t.me")
        self.assertEqual(telegram_url.path, f"/{self.bot_username}")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).decode().rstrip("=")
        self.assertEqual(params["code_challenge"], [challenge])
        received = parse_qs(telegram_url.query)["start"][0]
        receipt = received.removeprefix("gmail_")

        replay = await self.http.get("/auth/google", params={"state": state, "code": "auth-code"})
        self.assertEqual(replay.status_code, 400)
        self.google.assert_called_once()
        self.assertIn("недействительна", await self.core.confirm_google(self.guest_id, self.guest_id, "gmail", receipt))
        self.assertIn("/gmail", await self.core.unread_mail(self.user_id, self.user_id, 5))
        self.assertIn("подключён", await self.core.confirm_google(self.user_id, self.user_id, "gmail", receipt))
        self.assertIn("недействительна", await self.core.confirm_google(self.user_id, self.user_id, "gmail", receipt))
        self.assertIn("Непрочитанных писем нет", await self.core.unread_mail(self.user_id, self.user_id, 5))
        self.assertIn("/gmail", await self.core.unread_mail(self.guest_id, self.guest_id, 5))
        self.assertNotIn(b"private-refresh-token", self.runtime.repository.path.read_bytes())
        self.runtime.repository.delete_user(self.user_id)
        self.assertIn("/gmail", await self.core.unread_mail(self.user_id, self.user_id, 5))

    async def test_restarting_oauth_replaces_the_pending_link_and_groups_are_denied(self) -> None:
        with self.assertRaises(httpx.HTTPStatusError) as denied:
            await self.core.begin_google(self.user_id, -987, "gmail", self.bot_username)
        self.assertEqual(denied.exception.response.status_code, 403)
        old = await self.begin()
        await self.begin()
        response = await self.http.get("/auth/google", params={"state": old["state"][0], "code": "auth-code"})
        self.assertEqual(response.status_code, 400)
        self.google.assert_not_called()

    async def calendar_receipt(self, params: dict[str, list[str]]) -> str:
        response = await self.http.get("/auth/google", params={"state": params["state"][0], "code": "calendar-code"})
        self.assertEqual(response.status_code, 303)
        payload = parse_qs(urlsplit(response.headers["Location"]).query)["start"][0]
        self.assertTrue(payload.startswith("calendar_"))
        return payload.removeprefix("calendar_")

    async def test_calendar_and_mail_can_be_authorized_independently(self) -> None:
        mail = await self.begin("gmail")
        calendar = await self.begin("calendar")
        self.assertEqual(calendar["scope"], [PERSONAL_EVENTS_SCOPE])
        self.assertEqual(mail["scope"], [READ_SCOPE])
        receipt = await self.calendar_receipt(calendar)
        self.assertIn("недействительна", await self.core.confirm_google(self.user_id, self.user_id, "gmail", receipt))
        self.assertIn("недействительна", await self.core.confirm_google(self.guest_id, self.guest_id, "calendar", receipt))
        self.assertIn("подключён", await self.core.confirm_google(self.user_id, self.user_id, "calendar", receipt))
        service = self.runtime.conversation
        linked_calendar = await service.calendar_for(self.user_id)
        self.assertIsNone(await service.calendar_for(self.guest_id))
        self.assertIn("Личная встреча", (await linked_calendar.get_events("today"))["events"][0]["title"])
        self.assertIn("/gmail", await self.core.unread_mail(self.user_id, self.user_id, 5))
        response = await self.http.get("/auth/google", params={"state": mail["state"][0], "code": "auth-code"})
        self.assertEqual(response.status_code, 303)
        gmail_receipt = parse_qs(urlsplit(response.headers["Location"]).query)["start"][0].removeprefix("gmail_")
        self.assertIn("подключён", await self.core.confirm_google(self.user_id, self.user_id, "gmail", gmail_receipt))
        self.assertIn("Непрочитанных писем нет", await self.core.unread_mail(self.user_id, self.user_id, 5))
        self.runtime.repository.delete_user(self.user_id)
        self.assertIsNone(await service.calendar_for(self.user_id))

    async def test_calendar_writes_need_confirmation_for_the_current_account_and_do_not_unlock_shared_mail(self) -> None:
        receipt = await self.calendar_receipt(await self.begin("calendar"))
        await self.core.confirm_google(self.user_id, self.user_id, "calendar", receipt)
        date = (datetime.now(TZ) + timedelta(days=2)).date().isoformat()
        call = ChatCompletionMessage.model_validate({"role": "assistant", "tool_calls": [{
            "type": "function", "id": "new-event", "function": {"name": "create_calendar_event", "arguments": json.dumps({
                "calendar": "personal", "title": "Приём", "date": date, "start_time": "15:00",
            })},
        }]})
        service = self.runtime.conversation
        backend = SimpleNamespace(chat=AsyncMock(return_value=call))
        service.assistant = AssistantService(backend, mail=ImapMailTools("imap.example", "owner", "password"))
        answer = await service.answer("Запиши приём в календарь", self.user_id, self.user_id)
        self.assertIn("личном календаре", answer["result"])
        tools = backend.chat.await_args.args[1]
        self.assertNotIn("get_unread_emails", {tool["function"]["name"] for tool in tools})
        calls = self.google.call_count
        self.assertIn("недоступно", await service.resolve("confirm", answer["confirmation_id"], self.guest_id, self.guest_id))
        self.assertEqual(self.google.call_count, calls)
        self.assertIn("Событие создано", await service.resolve("confirm", answer["confirmation_id"], self.user_id, self.user_id))

        stale = await service.answer("Добавь встречу в календарь", self.user_id, self.user_id)
        receipt = await self.calendar_receipt(await self.begin("calendar"))
        await self.core.confirm_google(self.user_id, self.user_id, "calendar", receipt)
        calls = self.google.call_count
        self.assertIn("Календарь изменился", await service.resolve("confirm", stale["confirmation_id"], self.user_id, self.user_id))
        self.assertEqual(self.google.call_count, calls)

    async def test_bot_sends_google_button_for_both_integrations_and_confirms_start_payload(self) -> None:
        assistant = AsyncMock(spec=CoreClient)
        receipt = "a" * 24
        assistant.begin_google.return_value = ("Подключение", "https://accounts.google.com/test")
        assistant.confirm_google.return_value = "Google подключён."

        def update(text: str) -> Update:
            return Update.model_validate({"update_id": 1, "message": {
                "message_id": 1, "date": 1, "chat": {"id": self.user_id, "type": "private"},
                "from": {"id": self.user_id, "first_name": "Test", "is_bot": False}, "text": text,
            }})

        me = AsyncMock(return_value=SimpleNamespace(username=self.bot_username))
        async with Bot("123:testing").context() as bot:
            with (
                patch.object(Bot, "me", new=me),
                patch.object(Message, "answer", new_callable=AsyncMock) as answer,
            ):
                for integration in ("gmail", "calendar"):
                    with self.subTest(integration=integration):
                        await dp.feed_update(bot, update(f"/{integration}"), assistant=assistant)
                        assistant.begin_google.assert_awaited_with(self.user_id, self.user_id, integration, self.bot_username)
                        self.assertEqual(answer.call_args.kwargs["reply_markup"].inline_keyboard[0][0].url,
                                         "https://accounts.google.com/test")
                        await dp.feed_update(bot, update(f"/start {integration}_{receipt}"), assistant=assistant)
                        assistant.confirm_google.assert_awaited_with(self.user_id, self.user_id, integration, receipt)
                        answer.assert_awaited_with("Google подключён.")

    async def test_reminders_from_the_linked_calendar_only_go_to_its_telegram_user(self) -> None:
        receipt = await self.calendar_receipt(await self.begin("calendar"))
        await self.core.confirm_google(self.user_id, self.user_id, "calendar", receipt)
        self.runtime.alarm_store.initialize()
        for user_id in (self.user_id, self.guest_id):
            self.runtime.alarm_store.set_reminders(user_id, user_id, True)
        notifier = SimpleNamespace(send=AsyncMock(return_value=True))
        context = replace(self.runtime.scheduler_context(), notifier=notifier)
        await self.runtime.scheduler.send_event_reminders(context, datetime.now(TZ).timestamp())
        notifier.send.assert_awaited_once()
        self.assertEqual(notifier.send.await_args.args[0], self.user_id)
        self.assertIn("Личная встреча", notifier.send.await_args.args[1])
