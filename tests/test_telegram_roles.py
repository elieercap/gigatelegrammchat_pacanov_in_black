import re
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import httpx
from aiogram import Bot
from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.methods import GetWebhookInfo
from aiogram.types import Message, Update

from gigatelegrammchat_pacanov_in_black.bot import dp, home_keyboard, mail_keyboard
from gigatelegrammchat_pacanov_in_black.conversation import ConversationService
from gigatelegrammchat_pacanov_in_black.core import CoreRuntime, create_app


class TelegramRoleTests(IsolatedAsyncioTestCase):
    admin_id = 123
    other_id = 456

    async def asyncSetUp(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database_path = directory / "assistant.sqlite3"
        self.runtime = CoreRuntime(directory / ".env", database_path=self.database_path)
        self.runtime.repository.initialize()
        self.assistant = SimpleNamespace(
            answer=AsyncMock(return_value="Обычный ответ."),
            respond=AsyncMock(return_value=("Обычный ответ.", None)),
            transcribe=AsyncMock(return_value="Распознанный текст."),
            execute=AsyncMock(),
            unread_mail=AsyncMock(return_value="Непрочитанных писем нет."),
        )
        self.runtime.conversation = ConversationService(
            self.assistant,
            self.runtime.repository,
            admin_ids=frozenset({self.admin_id}),
        )
        app = create_app(self.runtime, "test-admin-password", AsyncMock())
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {self.runtime.bot_token}"},
            )
        )

    async def post_action(self, action: str, **fields: object) -> httpx.Response:
        return await self.client.post("/api/assistant", json={"action": action, **fields})

    async def test_admin_rotates_telegram_token_only_after_verification(self) -> None:
        old_token = "123:old_token"
        new_token = "456:new_token"
        self.runtime.env_path.write_text(
            f"LLM_PROVIDER=openrouter\nOPENROUTER_API_KEY=test-key\nBOT_TOKEN={old_token}\n",
            encoding="utf-8",
        )
        self.runtime.model_client = self.client
        webhook_checks = [
            TelegramUnauthorizedError(GetWebhookInfo(), "Unauthorized"),
            SimpleNamespace(url="https://example.test/telegram"),
            SimpleNamespace(url=""),
        ]
        with (
            patch.object(Bot, "get_webhook_info", side_effect=webhook_checks) as check,
            patch.object(self.runtime, "start_bot", new_callable=AsyncMock) as start,
        ):
            for expected_status in (400, 400, 200):
                response = await self.client.post(
                    "/api/settings",
                    auth=("admin", "test-admin-password"),
                    headers={"X-Admin-Request": "1"},
                    json={"settings": {"BOT_TOKEN": new_token}},
                )
                self.assertEqual(response.status_code, expected_status, response.text)
                self.assertNotIn(new_token, response.text)
                if expected_status == 400:
                    self.assertIn(old_token, self.runtime.env_path.read_text())
                    start.assert_not_awaited()
            self.assertEqual(check.await_count, 3)
            start.assert_awaited_once()
            self.assertEqual(start.await_args.args[0]["BOT_TOKEN"], new_token)
            self.assertIn(new_token, self.runtime.env_path.read_text())

    async def test_mail_actions_require_private_chat_and_gmail_owner_even_in_demo(self) -> None:
        self.runtime.conversation = ConversationService(
            self.assistant, self.runtime.repository, owner_id=self.admin_id, demo_access=True,
            gmail_owner_id=self.admin_id,
        )
        for user_id, chat_id in ((self.other_id, self.other_id), (self.admin_id, -987)):
            denied = await self.post_action("unread_mail", user_id=user_id, chat_id=chat_id, important=True)
            self.assertEqual(denied.status_code, 403, denied.text)
        self.assistant.unread_mail.assert_not_awaited()
        invalid = await self.post_action("unread_mail", user_id=self.admin_id, chat_id=self.admin_id, limit=11)
        self.assertEqual(invalid.status_code, 422, invalid.text)
        allowed = await self.post_action(
            "unread_mail", user_id=self.admin_id, chat_id=self.admin_id, limit=10, important=True,
        )
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(allowed.json()["result"], "Непрочитанных писем нет.")
        self.assistant.unread_mail.assert_awaited_once_with(10, important=True)

    async def test_mail_buttons_use_the_account_that_pressed_them(self) -> None:
        @asynccontextmanager
        async def progress(*args):
            yield

        with (
            patch.object(Bot, "__call__", new_callable=AsyncMock),
            patch.object(Message, "answer", new_callable=AsyncMock) as answer,
            patch("gigatelegrammchat_pacanov_in_black.bot.temporary_progress", progress),
        ):
            async with Bot("123:testing").context() as bot:
                home = home_keyboard().inline_keyboard[1][0]
                more = mail_keyboard(5).inline_keyboard[0][1]
                important = mail_keyboard(10).inline_keyboard[1][0]
                for button, limit, summary in ((home, 5, False), (more, 10, False), (important, 10, True)):
                    update = Update.model_validate({
                        "update_id": 1,
                        "callback_query": {
                            "id": "1", "chat_instance": "1", "data": button.callback_data,
                            "from": {"id": self.admin_id, "is_bot": False, "first_name": "User"},
                            "message": {
                                "message_id": 1, "date": 1,
                                "chat": {"id": self.admin_id, "type": "private"},
                                "from": {"id": 999, "is_bot": True, "first_name": "Bot"},
                            },
                        },
                    })
                    await dp.feed_update(bot, update, assistant=self.assistant)
                    self.assistant.unread_mail.assert_awaited_with(
                        self.admin_id, self.admin_id, limit, important=summary,
                    )
                    self.assertIn("Непрочитанных писем нет.", answer.await_args.args)

    async def test_transcript_preference_is_per_user_persistent_and_removed_with_data(self) -> None:
        for user_id in (self.admin_id, self.other_id):
            response = await self.post_action(
                "settings", user_id=user_id, chat_id=user_id
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()["show_transcript"])
            self.assertEqual(response.json()["result"], "Настройки пользователя")
            self.assertEqual(response.json()["is_admin"], user_id == self.admin_id)

        saved = await self.post_action(
            "set_settings", user_id=self.admin_id, chat_id=self.admin_id,
            show_transcript=False,
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertFalse(saved.json()["show_transcript"])
        self.assertEqual(saved.json()["result"], "Настройки сохранены.")

        admin = await self.post_action("settings", user_id=self.admin_id, chat_id=self.admin_id)
        other = await self.post_action("settings", user_id=self.other_id, chat_id=self.other_id)
        self.assertFalse(admin.json()["show_transcript"])
        self.assertTrue(other.json()["show_transcript"])
        self.assertTrue(admin.json()["is_admin"])
        self.assertFalse(other.json()["is_admin"])

        deleted = await self.post_action(
            "delete_data", user_id=self.admin_id, chat_id=self.admin_id
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        recreated = await self.post_action("settings", user_id=self.admin_id, chat_id=self.admin_id)
        self.assertTrue(recreated.json()["show_transcript"])

    async def test_preferences_and_admin_status_require_private_chat(self) -> None:
        for action, extra in (
            ("settings", {}),
            ("set_settings", {"show_transcript": False}),
            ("admin_status", {}),
        ):
            with self.subTest(action=action):
                response = await self.post_action(
                    action, user_id=self.admin_id, chat_id=-987, **extra
                )
                self.assertEqual(response.status_code, 403, response.text)

        self.assertTrue(self.runtime.repository.show_transcript(self.admin_id))

    async def test_admin_status_is_restricted_and_returns_only_aggregate_report(self) -> None:
        private_note = "СЕКРЕТНАЯ_ЗАПИСКА_Алисы_9831"
        await self.post_action(
            "answer", text=private_note, user_id=self.other_id, chat_id=self.other_id
        )
        allowed = await self.post_action(
            "admin_status", user_id=self.admin_id, chat_id=self.admin_id
        )
        self.assertEqual(allowed.status_code, 200, allowed.text)
        report = allowed.json()
        self.assertEqual(set(report), {"result"})
        text = report["result"]
        self.assertIsInstance(text, str)
        self.assertRegex(text, re.compile(r"Пользователи: 1"))
        self.assertRegex(text, re.compile(r"Сессии: 1"))
        self.assertRegex(text, re.compile(r"Сообщения: 2"))
        self.assertNotIn(private_note, text)
        self.assertNotRegex(text, re.compile(r"\b(?:123|456)\b"))
        self.assertNotRegex(text, re.compile(r"@\w+"))

        for user_id, chat_id in (
            (self.other_id, self.other_id),
            (self.admin_id, self.other_id),
            (self.other_id, self.admin_id),
        ):
            with self.subTest(user_id=user_id, chat_id=chat_id):
                denied = await self.post_action(
                    "admin_status", user_id=user_id, chat_id=chat_id
                )
                self.assertEqual(denied.status_code, 403, denied.text)

    async def test_forged_role_actions_without_worker_token_are_rejected(self) -> None:
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(self.runtime, "pw", AsyncMock())),
            base_url="http://localhost",
        )
        async with client:
            for action, extra in (
                ("settings", {}),
                ("set_settings", {"show_transcript": False}),
                ("admin_status", {}),
            ):
                with self.subTest(action=action):
                    response = await client.post(
                        "/api/assistant",
                        json={"action": action, "user_id": self.admin_id,
                              "chat_id": self.admin_id, **extra},
                    )
                    self.assertEqual(response.status_code, 401, response.text)

    async def test_role_changes_follow_the_configured_ids(self) -> None:
        self.runtime.model_client = await self.enterAsyncContext(httpx.AsyncClient())
        values = {
            "LLM_PROVIDER": "openrouter",
            "OPENROUTER_API_KEY": "test-key",
            "TELEGRAM_ADMIN_IDS": f"{self.admin_id}, {self.other_id}",
        }
        self.runtime.configure_assistant(values)
        allowed = await self.post_action(
            "admin_status", user_id=self.other_id, chat_id=self.other_id
        )
        self.assertEqual(allowed.status_code, 200, allowed.text)

        values["TELEGRAM_ADMIN_IDS"] = f"{self.admin_id}, invalid"
        with self.assertLogs("gigatelegrammchat_pacanov_in_black.core", level="WARNING"):
            self.runtime.configure_assistant(values)
        denied = await self.post_action(
            "admin_status", user_id=self.admin_id, chat_id=self.admin_id
        )
        self.assertEqual(denied.status_code, 403, denied.text)
