import asyncio
import json
from base64 import b64encode
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import httpx
from aiogram.types import Message
from openai.types.chat import ChatCompletionMessage

from gigatelegrammchat_pacanov_in_black.agent_protocol import Stage
from gigatelegrammchat_pacanov_in_black.assistant import AssistantService
from gigatelegrammchat_pacanov_in_black.backends import BackendConfig, LLMBackend
from gigatelegrammchat_pacanov_in_black.bot import (
    ReplyChoice, on_reply_choice, on_voice, response_keyboard, temporary_progress,
)
from gigatelegrammchat_pacanov_in_black.conversation import ConversationService
from gigatelegrammchat_pacanov_in_black.core import CoreRuntime, create_app
from gigatelegrammchat_pacanov_in_black.core_client import CoreClient

JPEG = b"\xff\xd8\xff\xe0fake-jpeg"


def tool_call(name: str, args: dict) -> ChatCompletionMessage:
    return ChatCompletionMessage.model_validate({
        "role": "assistant",
        "tool_calls": [{
            "type": "function", "id": name, "function": {
                "name": name, "arguments": json.dumps(args, ensure_ascii=False),
            },
        }],
    })


class AgentIntegrationTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        runtime = CoreRuntime(directory / ".env", directory / "test.sqlite3")
        runtime.repository.initialize()
        self.backend = SimpleNamespace(
            chat=AsyncMock(),
            complete=AsyncMock(return_value="Ответ для группы."),
            transcribe=AsyncMock(return_value="Добавь в список дел позвонить маме"),
            recognize_image=AsyncMock(return_value="Молоко\n2 кг яблок"),
        )
        runtime.conversation = ConversationService(AssistantService(self.backend), runtime.repository)
        app = create_app(runtime, "test-password", AsyncMock())
        self.core = CoreClient("http://localhost/api/assistant", runtime.bot_token)
        await self.core.aclose()
        self.core.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            headers={"Authorization": f"Bearer {runtime.bot_token}"},
        ))

    async def test_photo_then_context_tool_batch_with_stream_and_owner_isolation(self) -> None:
        progress = AsyncMock()
        response = await self.core.answer_photo(JPEG, "", 101, 101, progress=progress)
        self.assertIn("Молоко", response.text)
        progress.assert_awaited_once_with(Stage.OCR)
        self.backend.chat.assert_not_awaited()

        async def chat(messages, tools):
            self.assertIn("Молоко", messages[1]["content"])
            self.assertEqual(messages[1]["role"], "user")
            self.assertEqual(messages[3]["content"], "Добавь это в покупки")
            self.assertTrue(any(tool["function"]["name"] == "add_shopping_items" for tool in tools))
            if messages[-1]["role"] != "tool":
                return tool_call("add_shopping_items", {"titles": ["Молоко", "2 кг яблок"]})
            stored = json.loads(messages[-1]["content"])
            self.assertTrue(stored["ok"])
            return ChatCompletionMessage(role="assistant", content="Добавил молоко и 2 кг яблок.")

        self.backend.chat.side_effect = chat
        progress.reset_mock()
        response = await self.core.answer_for_user("Добавь это в покупки", 101, 101, progress=progress)
        self.assertIn("2 кг яблок", response.text)
        self.assertEqual([call.args[0] for call in progress.await_args_list], [
            Stage.CONTEXT, Stage.SHOPPING_WRITE,
        ])

        own = await self.core.personal_list("shopping", "list", 101, 101)
        self.assertEqual([item["title"] for item in own["items"]], ["2 кг яблок", "Молоко"])
        self.assertFalse((await self.core.personal_list("shopping", "list", 102, 102))["items"])
        self.assertFalse((await self.core.personal_list("todo", "list", 101, 101))["items"])
        picked_id = own["items"][0]["id"]
        await self.core.personal_list("shopping", "complete", 102, 102, item_id=picked_id)
        updated = await self.core.personal_list("shopping", "complete", 101, 101, item_id=picked_id)
        self.assertTrue(updated["items"][0]["done"])
        await self.core.delete_data(101, 101)
        self.assertFalse((await self.core.personal_list("shopping", "list", 101, 101))["items"])

    async def test_photo_caption_is_separate_from_ocr_and_can_use_todo(self) -> None:
        self.backend.recognize_image.return_value = "Позвонить в школу"

        async def chat(messages, _tools):
            if messages[-1]["role"] == "tool":
                return ChatCompletionMessage(role="assistant", content="Добавил задачу.")
            data = json.loads(messages[-1]["content"])
            self.assertEqual(data["подпись пользователя"], "Добавь задание в список дел")
            self.assertEqual(data["OCR-текст фотографии"], "Позвонить в школу")
            return tool_call("add_to_todo_list", {"title": data["OCR-текст фотографии"]})

        progress = AsyncMock()
        self.backend.chat.side_effect = chat
        await self.core.answer_photo(JPEG, "Добавь задание в список дел", 101, 101, progress=progress)
        self.assertEqual([call.args[0] for call in progress.await_args_list], [
            Stage.OCR, Stage.CONTEXT, Stage.TODO_WRITE,
        ])
        items = await self.core.personal_list("todo", "list", 101, 101)
        self.assertEqual([item["title"] for item in items["items"]], ["Позвонить в школу"])

    async def test_shopping_lookup_by_current_name_and_progress_cleanup(self) -> None:
        added = await self.core.personal_list("shopping", "add", 101, 101, title="Молоко 2 л")
        item_id = added["items"][0]["id"]
        await self.core.personal_list("shopping", "add", 102, 102, title="Молоко 1 л")

        async def chat(messages, _tools):
            if messages[-1]["role"] != "tool":
                return tool_call("get_shopping_list", {"query": "МОЛОКО"})
            if messages[-1]["tool_call_id"] == "get_shopping_list":
                data = json.loads(messages[-1]["content"])
                self.assertEqual([item["title"] for item in data["items"]], ["Молоко 2 л"])
                return tool_call("complete_shopping_item", {"item_id": item_id})
            return ChatCompletionMessage(role="assistant", content="Молоко отменено.")

        self.backend.chat.side_effect = chat
        status = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
        message = SimpleNamespace(answer=AsyncMock(return_value=status))
        async with temporary_progress(message, "Обрабатываю запрос") as progress:
            response = await self.core.answer_for_user("Молоко куплено", 101, 101, progress=progress)
        self.assertEqual(response.text, "Покупка отмечена купленной. Молоко 2 л (#1)")
        message.answer.assert_awaited_once()
        labels = [call.args[0] for call in status.edit_text.await_args_list]
        self.assertIn("⏳ Ищу в списке покупок", labels)
        self.assertIn("⏳ Обновляю список покупок", labels)
        status.delete.assert_awaited_once()

    async def test_voice_reaches_the_same_agent_and_clears_the_status(self) -> None:
        self.backend.chat.side_effect = [
            tool_call("add_to_todo_list", {"title": "Позвонить маме"}),
            ChatCompletionMessage(role="assistant", content="Добавил задачу."),
        ]
        status = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
        message = SimpleNamespace(
            chat=SimpleNamespace(type="private", id=101), from_user=SimpleNamespace(id=101),
            answer=AsyncMock(return_value=status), voice=object(),
            bot=SimpleNamespace(download=AsyncMock(return_value=BytesIO(b"OggS"))),
        )
        await on_voice(message, self.core)
        self.backend.transcribe.assert_awaited_once_with(b"OggS")
        self.assertIn("Распознал:", message.answer.await_args_list[1].args[0])
        self.assertEqual(message.answer.await_args_list[-1].args[0], "Задача добавлена. Позвонить маме (#1)")
        status.delete.assert_awaited_once()

    async def test_progress_is_removed_even_when_work_raises(self) -> None:
        status = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
        message = SimpleNamespace(answer=AsyncMock(return_value=status))
        with self.assertRaises(TimeoutError):
            async with temporary_progress(message, "Обрабатываю запрос") as progress:
                await progress(Stage.CONTEXT)
                raise TimeoutError
        status.delete.assert_awaited_once()

    async def test_agent_buttons_preserve_choice_context_and_are_single_use(self) -> None:
        progress = AsyncMock()
        prompt = "В какой список сохранить молоко?"
        self.backend.chat.side_effect = [
            tool_call("offer_reply_buttons", {"message": prompt, "options": ["В покупки", "В дела"]}),
            ChatCompletionMessage(role="assistant", content=""),
        ]
        response = await self.core.answer_for_user("Предложи варианты для молока", 101, 101, progress=progress)
        self.assertEqual(response.text, prompt)
        self.assertIn(Stage.REPLY_OPTIONS, [call.args[0] for call in progress.await_args_list])
        keyboard = response_keyboard(response)
        self.assertEqual([row[0].text for row in keyboard.inline_keyboard], ["В покупки", "В дела"])
        callback = ReplyChoice.unpack(keyboard.inline_keyboard[0][0].callback_data)
        rejected = await self.core.choose_reply(callback.id, 0, 102, 102, progress=progress)
        self.assertIn("Кнопка больше недоступна", rejected.text)
        invalid = await self.core.choose_reply(callback.id, 2, 101, 101, progress=progress)
        self.assertIn("Кнопка больше недоступна", invalid.text)

        async def followup(messages, _tools):
            if messages[-1]["role"] == "tool":
                return ChatCompletionMessage(role="assistant", content="Сохранено.")
            choice = json.loads(messages[-1]["content"])
            self.assertEqual(choice, {"выбранная кнопка": "В покупки", "сообщение с кнопками": prompt})
            self.assertIn(prompt, messages[2]["content"])
            return tool_call("add_to_shopping_list", {"title": "Молоко"})

        self.backend.chat.side_effect = followup
        status = SimpleNamespace(edit_text=AsyncMock(), delete=AsyncMock())
        message = Message.model_validate({"message_id": 1, "date": 0, "chat": {"id": 101, "type": "private"}})
        query = SimpleNamespace(message=message, from_user=SimpleNamespace(id=101), answer=AsyncMock())
        with (patch.object(Message, "answer", AsyncMock(return_value=status)) as sent,
              patch.object(Message, "edit_reply_markup", AsyncMock()) as cleared):
            await on_reply_choice(query, callback, self.core)
        query.answer.assert_awaited_once()
        cleared.assert_awaited_once_with(reply_markup=None)
        self.assertIn("Покупка добавлена. Молоко", sent.await_args.args[0])
        status.delete.assert_awaited_once()
        repeated = await asyncio.gather(*[
            self.core.choose_reply(callback.id, option, 101, 101, progress=progress)
            for option in (0, 1)
        ])
        self.assertTrue(all("Кнопка больше недоступна" in item.text for item in repeated))
        items = await self.core.personal_list("shopping", "list", 101, 101)
        self.assertEqual([item["title"] for item in items["items"]], ["Молоко"])

    async def test_group_cannot_request_ocr_or_use_private_context(self) -> None:
        await self.core.answer_photo(JPEG, "", 101, 101, progress=AsyncMock())
        self.backend.recognize_image.reset_mock()
        response = await self.core.client.post(self.core.url, json={
            "action": "photo", "user_id": 101, "chat_id": -10,
            "image": b64encode(JPEG).decode("ascii"),
        })
        self.assertEqual(response.status_code, 403)
        response = await self.core.client.post(self.core.url, json={
            "action": "answer", "user_id": 101, "chat_id": -10, "text": "Добавь это в список дел",
        })
        self.assertEqual(response.json(), {"result": "Ответ для группы."})
        self.backend.chat.assert_not_awaited()
        self.backend.recognize_image.assert_not_awaited()


class OCRBackendTests(IsolatedAsyncioTestCase):
    async def test_openrouter_uses_vision_model_with_data_url(self) -> None:
        async def handler(request):
            body = json.loads(request.content)
            self.assertEqual(body["model"], "google/gemini-2.5-flash-lite")
            url = body["messages"][-1]["content"][1]["image_url"]["url"]
            self.assertEqual(url, f"data:image/jpeg;base64,{b64encode(JPEG).decode('ascii')}")
            return httpx.Response(200, json={
                "id": "test", "object": "chat.completion", "created": 0,
                "model": body["model"],
                "choices": [{
                    "index": 0, "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "Молоко"},
                }],
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            config = BackendConfig.from_env({"OPENROUTER_API_KEY": "demo", "OPENROUTER_MODEL": "text-only"})
            backend = LLMBackend(config, client)
            self.assertEqual(await backend.recognize_image(JPEG, "image/jpeg"), "Молоко")

    async def test_openrouter_voice_falls_back_to_gemini_when_asr_returns_402(self) -> None:
        audio = b"OggS"
        endpoints = []

        async def handler(request):
            endpoints.append(request.url.path)
            if request.url.path.endswith("/audio/transcriptions"):
                return httpx.Response(402, json={"error": {"message": "Budget exceeded"}})
            body = json.loads(request.content)
            self.assertEqual(body["model"], "google/gemini-2.5-flash-lite")
            self.assertEqual(body["messages"][-1]["content"][1]["input_audio"], {
                "data": b64encode(audio).decode("ascii"), "format": "ogg",
            })
            return httpx.Response(200, json={
                "id": "test", "object": "chat.completion", "created": 0,
                "model": body["model"],
                "choices": [{
                    "index": 0, "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "Добавь задачу."},
                }],
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            config = BackendConfig.from_env({"OPENROUTER_API_KEY": "demo"})
            backend = LLMBackend(config, client)
            self.assertEqual(await backend.transcribe(audio), "Добавь задачу.")
        self.assertEqual(endpoints, ["/api/v1/audio/transcriptions", "/api/v1/chat/completions"])
