import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import httpx
from openai.types.chat import ChatCompletionMessage

from gigatelegrammchat_pacanov_in_black.backends import LLMBackend
from gigatelegrammchat_pacanov_in_black.calendar_mcp import CalendarMCP
from gigatelegrammchat_pacanov_in_black.core import CoreRuntime, create_app


class AdminChatTests(IsolatedAsyncioTestCase):
    async def test_provider_switch_keeps_test_context_and_isolates_telegram(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        env = directory / ".env"
        env.write_text(
            "LLM_PROVIDER=openrouter\nOPENROUTER_API_KEY=test-key\n"
            "ASSISTANT_DEMO_ACCESS=true\nCALENDAR_MCP_URL=http://localhost/calendar\n"
            "CALENDAR_MCP_OWNER_ID=1\n",
            encoding="utf-8",
        )
        runtime = CoreRuntime(env, telegram_enabled=False)
        app = create_app(runtime, "test-password", AsyncMock())
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.assertTrue(runtime.conversation.has_personal_access(1))
        runtime.repository.append_exchange(1, 1, "Живая история", "Ответ Telegram", time())
        client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
            auth=("admin", "test-password"), headers={"X-Admin-Request": "1"},
        ))

        calls = []

        async def chat(backend, messages, _tools=None, **_kwargs):
            history = [message["content"] for message in messages if message["role"] == "user"]
            calls.append((backend.config.provider, history))
            return ChatCompletionMessage(role="assistant", content="Ответ модели")

        calendars = AsyncMock(side_effect=AssertionError("Тестовый чат обратился к личному календарю"))
        with patch.object(LLMBackend, "chat", chat), patch.object(CalendarMCP, "list_tools", calendars):
            chats = "/api/test-chats"
            first = (await client.post(chats)).json()["id"]
            second = (await client.post(chats)).json()["id"]
            first_messages = f"{chats}/{first}/messages"
            opened = await client.post(first_messages, json={"text": "Запомни молоко"})
            self.assertEqual(opened.status_code, 200, opened.text)
            settings = await client.post("/api/settings", json={"settings": {
                "LLM_PROVIDER": "gigachat", "TEAM_KEY": "test-team-key",
            }})
            self.assertEqual(settings.status_code, 200, settings.text)
            continued = await client.post(first_messages, json={"text": "Что запомнил?"})
            independent = await client.post(f"{chats}/{second}/messages", json={"text": "Что запомнил?"})
            self.assertEqual(continued.status_code, 200, continued.text)
            self.assertEqual(independent.status_code, 200, independent.text)

        self.assertEqual(calls, [
            ("openrouter", ["Запомни молоко"]),
            ("gigachat", ["Запомни молоко", "Что запомнил?"]),
            ("gigachat", ["Что запомнил?"]),
        ])
        self.assertEqual(runtime.repository.status(time())["messages"], 2)
        calendars.assert_not_called()
