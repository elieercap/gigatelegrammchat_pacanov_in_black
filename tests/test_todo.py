"""Integration coverage for the private todo-list API."""

import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

import httpx
from openai import APIError
from openai.types.chat import ChatCompletionMessage

from gigatelegrammchat_pacanov_in_black.assistant import AssistantService
from gigatelegrammchat_pacanov_in_black.conversation import ConversationService
from gigatelegrammchat_pacanov_in_black.core import CoreRuntime, create_app


class TodoEndpointTests(IsolatedAsyncioTestCase):
    owner_id = 123
    other_id = 456

    async def asyncSetUp(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database_path = directory / "assistant.sqlite3"
        self.runtime = CoreRuntime(directory / ".env", database_path=self.database_path)
        self.runtime.repository.initialize()
        assistant = SimpleNamespace(
            answer=AsyncMock(return_value="Обычный ответ."),
            respond=AsyncMock(return_value=("Обычный ответ.", None)),
            transcribe=AsyncMock(return_value="Распознанный текст."),
            execute=AsyncMock(),
        )
        self.runtime.conversation = ConversationService(assistant, self.runtime.repository)
        app = create_app(self.runtime, "test-admin-password", AsyncMock())
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {self.runtime.bot_token}"},
            )
        )

    async def post_todo(self, operation: str, user_id: int, **fields: object) -> httpx.Response:
        return await self.client.post(
            "/api/assistant",
            json={"action": "todo", "operation": operation,
                  "user_id": user_id, "chat_id": user_id, **fields},
        )

    async def test_crud_is_scoped_to_owner_and_ids_are_not_reused(self) -> None:
        added = await self.post_todo("add", self.owner_id, title="Submit quarterly report")
        self.assertEqual(added.status_code, 200, added.text)
        item = added.json()["items"][0]
        self.assertEqual(item["title"], "Submit quarterly report")
        self.assertFalse(item["done"])
        first_id = item["id"]

        other = await self.post_todo("add", self.other_id, title="Buy tea")
        other_id = other.json()["items"][0]["id"]
        self.assertNotEqual(first_id, other_id)

        completed = await self.post_todo("complete", self.owner_id, item_id=first_id)
        self.assertEqual(completed.status_code, 200, completed.text)
        self.assertTrue(next(x for x in completed.json()["items"] if x["id"] == first_id)["done"])
        reopened = await self.post_todo("reopen", self.owner_id, item_id=first_id)
        self.assertEqual(reopened.status_code, 200, reopened.text)
        self.assertFalse(next(x for x in reopened.json()["items"] if x["id"] == first_id)["done"])

        # A foreign owner cannot change the item, even when they know its ID.
        await self.post_todo("complete", self.other_id, item_id=first_id)
        owner_list = (await self.post_todo("list", self.owner_id)).json()["items"]
        self.assertFalse(next(x for x in owner_list if x["id"] == first_id)["done"])
        self.assertEqual({x["id"] for x in (await self.post_todo("list", self.other_id)).json()["items"]}, {other_id})

        deleted = await self.post_todo("delete", self.owner_id, item_id=first_id)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertNotIn(first_id, {x["id"] for x in deleted.json()["items"]})
        replacement = await self.post_todo("add", self.owner_id, title="Schedule review")
        self.assertGreater(replacement.json()["items"][0]["id"], other_id)
        self.assertNotEqual(replacement.json()["items"][0]["id"], first_id)

    async def test_private_chat_authentication_and_malformed_requests(self) -> None:
        for operation, extra in (("list", {}), ("add", {"title": "x"}),
                                 ("complete", {"item_id": 1})):
            with self.subTest(operation=operation):
                response = await self.client.post(
                    "/api/assistant",
                    json={"action": "todo", "operation": operation,
                          "user_id": self.owner_id, "chat_id": -99, **extra},
                )
                self.assertEqual(response.status_code, 403, response.text)

        malformed = await self.post_todo("add", self.owner_id)
        self.assertEqual(malformed.status_code, 422, malformed.text)
        malformed = await self.post_todo("list", self.owner_id, unexpected=True)
        self.assertEqual(malformed.status_code, 422, malformed.text)

        unauthenticated = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(self.runtime, "pw", AsyncMock())),
            base_url="http://localhost",
        )
        async with unauthenticated:
            response = await unauthenticated.post(
                "/api/assistant",
                json={"action": "todo", "operation": "list",
                      "user_id": self.owner_id, "chat_id": self.owner_id},
            )
        self.assertEqual(response.status_code, 401, response.text)

    async def test_titles_are_encrypted_and_user_deletion_cascades(self) -> None:
        secret = "PRIVATE_TODO_TITLE_7f31"
        created = await self.post_todo("add", self.owner_id, title=secret)
        self.assertEqual(created.status_code, 200, created.text)
        self.assertNotIn(secret.encode(), self.database_path.read_bytes())
        with closing(sqlite3.connect(self.database_path)) as connection:
            count = connection.execute("SELECT COUNT(*) FROM todo_list").fetchone()[0]
        self.assertEqual(count, 1)

        deleted = await self.post_action("delete_data", user_id=self.owner_id, chat_id=self.owner_id)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        with closing(sqlite3.connect(self.database_path)) as connection:
            count = connection.execute("SELECT COUNT(*) FROM todo_list").fetchone()[0]
        self.assertEqual(count, 0)
        self.assertEqual((await self.post_todo("list", self.owner_id)).json()["items"], [])

    async def test_normal_message_calls_todo_tool_for_sender_only(self) -> None:
        tool_call = ChatCompletionMessage.model_validate({
            "role": "assistant", "content": None,
            "tool_calls": [
                {"id": "forged", "type": "function", "function": {
                    "name": "add_to_todo_list",
                    "arguments": '{"title":"Другая задача","user_id":456}',
                }},
                {"id": "valid", "type": "function", "function": {
                    "name": "add_to_todo_list", "arguments": '{"title":"Оплатить интернет"}',
                }},
            ],
        })
        backend = SimpleNamespace(chat=AsyncMock(side_effect=[
            tool_call, ChatCompletionMessage(role="assistant", content="Задача добавлена."),
        ]))
        self.runtime.conversation.assistant = AssistantService(backend)
        reply = await self.post_action(
            "answer", user_id=self.owner_id, chat_id=self.owner_id,
            text="Добавь в список дел оплатить интернет",
        )
        self.assertEqual(reply.json(), {"result": "Задача добавлена. Оплатить интернет (#1)"})
        own_list = (await self.post_todo("list", self.owner_id)).json()
        self.assertEqual([item["title"] for item in own_list["items"]], ["Оплатить интернет"])
        self.assertFalse((await self.post_todo("list", self.other_id)).json()["items"])

    async def test_removing_last_task_on_page_moves_to_previous_page(self) -> None:
        for number in range(8):
            await self.post_todo("add", self.owner_id, title=f"Задача {number}")
        second_page = (await self.post_todo("list", self.owner_id, page=2)).json()
        self.assertEqual(second_page["page"], 2)
        self.assertEqual(len(second_page["items"]), 1)
        last_id = second_page["items"][0]["id"]
        remaining = (await self.post_todo("delete", self.owner_id, item_id=last_id, page=2)).json()
        self.assertEqual(remaining["page"], 1)
        self.assertEqual(remaining["pages"], 1)
        self.assertEqual(len(remaining["items"]), 7)

    async def test_model_failure_after_add_still_reports_saved_task(self) -> None:
        tool_call = ChatCompletionMessage.model_validate({
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "add", "type": "function", "function": {
                "name": "add_to_todo_list", "arguments": '{"title":"Проверить почту"}',
            }}],
        })
        backend = SimpleNamespace(chat=AsyncMock(side_effect=[
            tool_call, APIError("Unavailable", httpx.Request("POST", "http://localhost"), body=None),
        ]))
        self.runtime.conversation.assistant = AssistantService(backend)
        reply = await self.post_action(
            "answer", user_id=self.owner_id, chat_id=self.owner_id,
            text="Добавь задачу проверить почту",
        )
        self.assertIn("Задача добавлена", reply.json()["result"])
        items = (await self.post_todo("list", self.owner_id)).json()["items"]
        self.assertEqual([item["title"] for item in items], ["Проверить почту"])

    async def post_action(self, action: str, **fields: object) -> httpx.Response:
        return await self.client.post("/api/assistant", json={"action": action, **fields})
