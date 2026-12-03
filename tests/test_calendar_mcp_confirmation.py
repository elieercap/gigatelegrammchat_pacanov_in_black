import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import httpx

from gigatelegrammchat_pacanov_in_black.assistant import CalendarProposal
from gigatelegrammchat_pacanov_in_black.conversation import CONFIRMATION_TTL, ConversationService
from gigatelegrammchat_pacanov_in_black.core import CoreRuntime, create_app


class CalendarConfirmationTests(IsolatedAsyncioTestCase):
    owner_id = 123
    preview = "Подтвердите создание встречи."
    executed = "Встреча создана."
    unavailable = "Подтверждение недоступно или уже обработано."

    async def asyncSetUp(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database_path = directory / "assistant.sqlite3"
        self.runtime = CoreRuntime(directory / ".env", database_path=self.database_path)
        self.runtime.repository.initialize()
        self.proposal = CalendarProposal(
            name="create_calendar_event",
            arguments={"title": "Встреча"},
        )
        self.assistant = SimpleNamespace(
            answer=AsyncMock(return_value="Обычный ответ."),
            respond=AsyncMock(side_effect=lambda text, *, lists, allow_calendar, history, memory, progress: (
                (self.preview, self.proposal) if allow_calendar else ("Обычный ответ.", None)
            )),
            execute=AsyncMock(return_value=self.executed),
        )
        self.runtime.conversation = ConversationService(
            self.assistant, self.runtime.repository, owner_id=self.owner_id
        )
        app = create_app(self.runtime, "test-admin-password", AsyncMock())
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {self.runtime.bot_token}"},
            )
        )

    async def post_action(self, action: str, **fields: str | int) -> dict[str, str]:
        response = await self.client.post("/api/assistant", json={"action": action, **fields})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def request_confirmation(self) -> str:
        reply = await self.post_action(
            "answer", text="Создай встречу.", user_id=self.owner_id, chat_id=self.owner_id
        )
        self.assertEqual(reply["result"], self.preview)
        self.assertTrue(reply["confirmation_id"])
        self.assistant.execute.assert_not_awaited()
        return reply["confirmation_id"]

    async def resolve(self, action: str, confirmation_id: str) -> dict[str, str]:
        return await self.post_action(
            action, confirmation_id=confirmation_id, user_id=self.owner_id, chat_id=self.owner_id
        )

    async def test_confirmation_executes_once_during_concurrent_request_and_replay(self) -> None:
        confirmation_id = await self.request_confirmation()
        started = asyncio.Event()
        retry_started = asyncio.Event()
        release = asyncio.Event()

        async def execute(_proposal: object) -> str:
            started.set()
            await release.wait()
            return self.executed

        async def retry() -> dict[str, str]:
            retry_started.set()
            return await self.resolve("confirm", confirmation_id)

        self.assistant.execute.side_effect = execute
        first = asyncio.create_task(self.resolve("confirm", confirmation_id))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            second = asyncio.create_task(retry())
            await retry_started.wait()
        finally:
            release.set()
            original = await first

        self.assertEqual(original, {"result": self.executed})
        self.assertEqual(await asyncio.wait_for(second, timeout=5), {"result": self.unavailable})
        self.assertEqual(await self.resolve("confirm", confirmation_id), {"result": self.unavailable})
        self.assistant.execute.assert_awaited_once_with(self.proposal)

    async def test_calendar_proposals_and_confirmation_require_owner_in_private_chat(self) -> None:
        unauthorized_identities = (
            {"user_id": 456, "chat_id": 456},
            {"user_id": 456, "chat_id": self.owner_id},
            {"user_id": self.owner_id, "chat_id": -789},
        )
        for identity in ({}, *unauthorized_identities):
            with self.subTest(identity=identity):
                reply = await self.post_action("answer", text="Создай встречу.", **identity)
                self.assertEqual(reply, {"result": "Обычный ответ."})
        self.assistant.respond.assert_awaited_once()
        self.assertFalse(self.assistant.respond.await_args.kwargs["allow_calendar"])

        confirmation_id = await self.request_confirmation()
        for identity in unauthorized_identities:
            with self.subTest(identity=identity):
                for action in ("confirm", "cancel"):
                    reply = await self.post_action(action, confirmation_id=confirmation_id, **identity)
                    self.assertEqual(reply, {"result": self.unavailable})
        self.assistant.execute.assert_not_awaited()

        self.assertEqual(await self.resolve("confirm", confirmation_id), {"result": self.executed})
        self.assistant.execute.assert_awaited_once_with(self.proposal)

    async def test_cancellation_consumes_confirmation_without_execution(self) -> None:
        confirmation_id = await self.request_confirmation()
        self.assertEqual(await self.resolve("cancel", confirmation_id), {"result": "Изменение отменено."})
        self.assertEqual(await self.resolve("confirm", confirmation_id), {"result": self.unavailable})
        self.assistant.execute.assert_not_awaited()

    async def test_expired_confirmation_cannot_execute(self) -> None:
        with patch("gigatelegrammchat_pacanov_in_black.conversation.time", return_value=100) as clock:
            confirmation_id = await self.request_confirmation()
            clock.return_value += CONFIRMATION_TTL
            reply = await self.resolve("confirm", confirmation_id)
        self.assertEqual(reply, {"result": self.unavailable})
        self.assistant.execute.assert_not_awaited()

    async def test_database_status_reports_aggregates_and_user_can_delete_own_history(self) -> None:
        confirmation_id = await self.request_confirmation()
        other_user_id = 456
        private_message = "Моя личная заметка с уникальным содержанием."
        await self.post_action("answer", text=private_message, user_id=other_user_id, chat_id=other_user_id)
        self.assertNotIn(private_message.encode(), self.database_path.read_bytes())

        unauthorized = await self.client.get("/api/database")
        self.assertEqual(unauthorized.status_code, 401)
        auth = ("admin", "test-admin-password")
        response = await self.client.get("/api/database", auth=auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "status": "ok",
            "users": 2,
            "sessions": 2,
            "messages": 4,
            "pending_confirmations": 1,
            "shopping_items": 0,
            "todo_items": 0,
        })

        await self.post_action("delete_data", user_id=self.owner_id, chat_id=self.owner_id)
        response = await self.client.get("/api/database", auth=auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "status": "ok",
            "users": 1,
            "sessions": 1,
            "messages": 2,
            "pending_confirmations": 0,
            "shopping_items": 0,
            "todo_items": 0,
        })
        self.assertFalse(self.runtime.repository.history(self.owner_id, self.owner_id, limit=2))
        other_history = self.runtime.repository.history(other_user_id, other_user_id, limit=2)
        self.assertEqual([message["content"] for message in other_history], [private_message, "Обычный ответ."])
        self.assertEqual(await self.resolve("confirm", confirmation_id), {"result": self.unavailable})
        self.assistant.execute.assert_not_awaited()
