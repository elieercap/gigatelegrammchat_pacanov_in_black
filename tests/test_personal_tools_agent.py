"""Календари Google и почта IMAP внутри цикла агента и шлюза подтверждений."""

import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import httpx
from openai.types.chat import ChatCompletionMessage

from gigatelegrammchat_pacanov_in_black.agent_protocol import Stage
from gigatelegrammchat_pacanov_in_black.assistant import AssistantService
from gigatelegrammchat_pacanov_in_black.conversation import ConversationService
from gigatelegrammchat_pacanov_in_black.core import CoreRuntime
from gigatelegrammchat_pacanov_in_black.google_calendar import GoogleCalendarTools
from gigatelegrammchat_pacanov_in_black.mail_imap import ImapMailTools
from gigatelegrammchat_pacanov_in_black.yandex_calendar import YandexCalendarTools
from test_google_calendar import ACCOUNT, FAMILY_ID, NOW, WORK_ID, FakeGoogle, timed
from test_mail_imap import SECRET_TAIL, FakeIMAP

OWNER = 101
GUEST = 202


def tool_call(name: str, args: dict) -> ChatCompletionMessage:
    return ChatCompletionMessage.model_validate({
        "role": "assistant",
        "tool_calls": [{
            "type": "function", "id": name, "function": {
                "name": name, "arguments": json.dumps(args, ensure_ascii=False),
            },
        }],
    })


def final(text: str) -> ChatCompletionMessage:
    return ChatCompletionMessage(role="assistant", content=text)


class PersonalToolsAgentTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.runtime = CoreRuntime(directory / ".env", directory / "test.sqlite3")
        self.runtime.repository.initialize()
        self.runtime.alarm_store.initialize()
        FakeIMAP.instances.clear()
        FakeIMAP.login_error = False
        self.enterContext(patch("imaplib.IMAP4_SSL", FakeIMAP))
        self.google = FakeGoogle()
        self.google.events[WORK_ID] = [
            timed("w1", "Созвон", "2026-12-03T10:00:00+09:00", "2026-12-03T11:00:00+09:00"),
        ]
        self.google.events[FAMILY_ID] = [
            timed("f1", "Ужин", "2026-12-03T18:30:00+09:00", "2026-12-03T20:00:00+09:00"),
        ]
        calendar = GoogleCalendarTools(
            ACCOUNT, {"work": WORK_ID, "family": FAMILY_ID}, self.google, now=lambda: NOW
        )
        mail = ImapMailTools("imap.yandex.ru", "demo@yandex.ru", "app-password")
        self.backend = SimpleNamespace(chat=AsyncMock(), complete=AsyncMock(return_value="Без инструментов."))
        self.assistant = AssistantService(self.backend, calendar, mail)
        self.stages: list[Stage] = []

    def conversation(self, *, demo_access: bool = False, alarms: bool = False) -> ConversationService:
        return ConversationService(
            self.assistant, self.runtime.repository, OWNER, demo_access=demo_access,
            alarms=self.runtime.alarm_store if alarms else None,
        )

    def offered_tools(self, call_index: int = 0) -> set[str]:
        tools = self.backend.chat.await_args_list[call_index].args[1] or []
        return {tool["function"]["name"] for tool in tools}

    async def test_mail_summary_uses_only_metadata(self) -> None:
        seen = {}

        async def chat(messages, tools=None):
            if len(messages) == 2:
                return tool_call("get_unread_emails", {"limit": 2})
            seen["tool"] = messages[-1]["content"]
            seen["system"] = messages[0]["content"]
            return final("У тебя 3 непрочитанных письма.")

        self.backend.chat.side_effect = chat
        reply = await self.conversation().answer(
            "Есть новые письма?", OWNER, OWNER, progress=self.stages.append
        )
        self.assertEqual(reply, {"result": "У тебя 3 непрочитанных письма."})
        self.assertIn(Stage.MAIL, self.stages)
        self.assertIn("get_unread_emails", self.offered_tools())
        self.assertIn("Иван Петров", seen["tool"])
        self.assertNotIn(SECRET_TAIL, seen["tool"])
        self.assertIn("полного текста нет", seen["system"])
        self.assertTrue(FakeIMAP.instances[0].readonly)

    async def test_calendar_read_is_merged_and_labelled_for_model(self) -> None:
        seen = {}

        async def chat(messages, tools=None):
            if len(messages) == 2:
                return tool_call("get_calendar_events", {"date": "today", "calendars": ["work", "family"]})
            seen["tool"] = json.loads(messages[-1]["content"])
            return final("Сегодня два события.")

        self.backend.chat.side_effect = chat
        await self.conversation().answer("Какие у меня сегодня планы?", OWNER, OWNER, progress=self.stages.append)
        self.assertIn(Stage.CALENDAR, self.stages)
        self.assertEqual(
            [(event["calendar"], event["title"]) for event in seen["tool"]["events"]],
            [("[Работа]", "Созвон"), ("[Семья]", "Ужин")],
        )

    async def test_calendar_change_shows_readable_preview_and_executes_after_confirmation(self) -> None:
        self.backend.chat.side_effect = [tool_call("create_calendar_event", {
            "calendar": "family", "title": "Врач", "date": "2026-12-04", "start_time": "15:00",
        })]
        conversation = self.conversation()
        reply = await conversation.answer(
            "Запиши встречу с врачом на завтра в 15:00 в семейный", OWNER, OWNER
        )
        self.assertEqual(
            reply["result"], "Создать событие в семейном календаре?\n\n«Врач»\nпт 04.12 15:00–16:00"
        )
        self.assertFalse([call for call in self.google.requests("POST") if "/events" in call[1]])
        result = await conversation.resolve("confirm", reply["confirmation_id"], OWNER, OWNER)
        self.assertEqual(result, "Событие создано: [Семья] «Врач», пт 04.12 15:00–16:00.")
        self.assertEqual(len([call for call in self.google.requests("POST") if "/events" in call[1]]), 1)

    async def test_invalid_change_goes_back_to_model_without_confirmation(self) -> None:
        seen = {}

        async def chat(messages, tools=None):
            if len(messages) == 2:
                return tool_call("create_calendar_event", {
                    "calendar": "work", "title": "Планёрка", "date": "2025-12-04", "start_time": "09:00",
                })
            seen["tool"] = messages[-1]["content"]
            return final("Уточни, пожалуйста, дату.")

        self.backend.chat.side_effect = chat
        reply = await self.conversation().answer("Запиши планёрку на 4 декабря в 9", OWNER, OWNER)
        self.assertEqual(reply, {"result": "Уточни, пожалуйста, дату."})
        self.assertIn("уже прошло", seen["tool"])

    async def test_guest_has_no_personal_tools_unless_demo_access(self) -> None:
        self.backend.chat.return_value = final("Ответ.")
        await self.conversation().answer("Есть новые письма?", GUEST, GUEST)
        self.assertFalse(self.offered_tools() & {"get_unread_emails", "get_calendar_events"})

        await self.conversation(demo_access=True).answer("Есть новые письма?", GUEST, GUEST)
        self.assertTrue({"get_unread_emails", "get_calendar_events"} <= self.offered_tools(1))

    async def test_demo_guest_cannot_access_gmail_oauth(self) -> None:
        from gigatelegrammchat_pacanov_in_black.gmail import GmailMailTools

        values = {
            "LLM_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "test-key",
            "ASSISTANT_OWNER_ID": str(OWNER), "ASSISTANT_DEMO_ACCESS": "true",
            "GMAIL_OAUTH_CLIENT_ID": "web-id", "GMAIL_OAUTH_CLIENT_SECRET": "web-secret",
            "GMAIL_OAUTH_REFRESH_TOKEN": "refresh",
            "CALENDAR_MCP_URL": "https://calendar.example/mcp", "CALENDAR_MCP_OWNER_ID": str(GUEST),
        }
        self.runtime.model_client = await self.enterAsyncContext(httpx.AsyncClient())
        with patch("gigatelegrammchat_pacanov_in_black.core.LLMBackend", return_value=self.backend):
            self.runtime.configure_assistant(values)
        conversation = self.runtime.conversation
        self.assertIsInstance(conversation.assistant._mail, GmailMailTools)
        self.backend.chat.return_value = final("Ответ.")
        await conversation.answer("Есть новые письма?", GUEST, GUEST)
        await conversation.answer("Есть новые письма?", OWNER, OWNER)
        self.assertNotIn("get_unread_emails", self.offered_tools(0))
        self.assertIn("get_unread_emails", self.offered_tools(1))

    async def test_demo_confirmation_belongs_to_requesting_user(self) -> None:
        self.backend.chat.side_effect = [tool_call("cancel_calendar_event", {"event_id": "work:w1"})]
        conversation = self.conversation(demo_access=True)
        reply = await conversation.answer("Отмени созвон", GUEST, GUEST)
        self.assertEqual(reply["result"], "Отменить событие [Работа] «Созвон»?\n\nчт 03.12 10:00–11:00")
        unavailable = "Подтверждение недоступно или уже обработано."
        self.assertEqual(await conversation.resolve("confirm", reply["confirmation_id"], OWNER, OWNER), unavailable)
        self.assertFalse(self.google.requests("DELETE"))
        result = await conversation.resolve("confirm", reply["confirmation_id"], GUEST, GUEST)
        self.assertEqual(result, "Событие отменено: [Работа] «Созвон», чт 03.12 10:00–11:00.")
        self.assertEqual(len(self.google.requests("DELETE")), 1)

    async def test_core_settings_enable_calendar_mail_and_demo_access(self) -> None:
        values = {
            "LLM_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "test-key",
            "ASSISTANT_DEMO_ACCESS": "true",
            "GOOGLE_SERVICE_ACCOUNT_JSON": base64.b64encode(json.dumps(ACCOUNT).encode()).decode(),
            "GOOGLE_CALENDAR_WORK_ID": WORK_ID, "GOOGLE_CALENDAR_FAMILY_ID": FAMILY_ID,
            "MAIL_IMAP_HOST": "imap.yandex.ru", "MAIL_IMAP_USER": "demo@yandex.ru",
            "MAIL_IMAP_PASSWORD": "app-password",
        }
        self.runtime.model_client = await self.enterAsyncContext(httpx.AsyncClient())
        self.runtime.configure_assistant(values)
        conversation = self.runtime.conversation
        self.assertTrue(conversation.demo_access)
        self.assertTrue(conversation.has_personal_access(GUEST))
        self.assertIsInstance(conversation.assistant._calendar, GoogleCalendarTools)
        self.assertIsInstance(conversation.assistant._mail, ImapMailTools)

        with self.assertLogs("gigatelegrammchat_pacanov_in_black.core", level="WARNING") as logs:
            self.runtime.configure_assistant({**values, "ASSISTANT_DEMO_ACCESS": "", "MAIL_IMAP_PASSWORD": ""})
        self.assertIsNone(self.runtime.conversation.assistant._mail)
        self.assertTrue(any("никому не доступны" in line for line in logs.output))

    async def test_core_settings_enable_yandex_calendar(self) -> None:
        values = {
            "LLM_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "test-key", "ASSISTANT_OWNER_ID": str(OWNER),
            "YANDEX_CALDAV_USER": "demo@yandex.ru", "YANDEX_CALDAV_PASSWORD": "app-password",
        }
        self.runtime.model_client = await self.enterAsyncContext(httpx.AsyncClient())
        self.runtime.configure_assistant(values)
        calendar = self.runtime.conversation.assistant._calendar
        self.assertIsInstance(calendar, YandexCalendarTools)
        self.assertEqual(calendar.calendars, {"work": "Работа", "family": "Семья"})
        self.assertTrue(hasattr(self.runtime.scheduler_context().calendar, "upcoming"))

        with self.assertLogs("gigatelegrammchat_pacanov_in_black.core", level="WARNING") as logs:
            self.runtime.configure_assistant({**values, "YANDEX_CALDAV_PASSWORD": ""})
        self.assertIsNone(self.runtime.conversation.assistant._calendar)
        self.assertTrue(any("Яндекс Календарь выключен" in line for line in logs.output))

    async def test_postpone_button_shows_preview_and_needs_confirmation(self) -> None:
        conversation = self.conversation(alarms=True)
        store = self.runtime.alarm_store
        arguments = {"event_id": "work:w1", "date": "2026-12-03", "start_time": "10:15"}
        token = store.store_postpone(OWNER, OWNER, arguments, time() + 3600, time())
        self.assertEqual(
            await conversation.postpone_event(token, GUEST, GUEST),
            {"result": "Кнопка больше недоступна. Попроси перенести событие сообщением."},
        )
        reply = await conversation.postpone_event(token, OWNER, OWNER)
        self.assertEqual(
            reply["result"],
            "Перенести событие [Работа] «Созвон»?\n\nБыло: чт 03.12 10:00–11:00\nСтанет: чт 03.12 10:15–11:15",
        )
        self.assertFalse(self.google.requests("PATCH"), "без подтверждения календарь не меняется")
        again = await conversation.postpone_event(token, OWNER, OWNER)
        self.assertNotIn("confirmation_id", again, "кнопка одноразовая")
        result = await conversation.resolve("confirm", reply["confirmation_id"], OWNER, OWNER)
        self.assertEqual(result, "Событие перенесено: [Работа] «Созвон», чт 03.12 10:15–11:15.")
        body = self.google.requests("PATCH")[0][2]["json"]
        self.assertEqual(body["start"]["dateTime"], "2026-12-03T10:15:00+09:00")
        self.assertEqual(body["end"]["dateTime"], "2026-12-03T11:15:00+09:00")
        self.assertEqual(
            await conversation.resolve("confirm", token, OWNER, OWNER),
            "Подтверждение недоступно или уже обработано.",
            "токен кнопки нельзя подтвердить напрямую, минуя показ изменения",
        )

    async def test_snooze_and_morning_digest(self) -> None:
        conversation = self.conversation(alarms=True)
        store = self.runtime.alarm_store
        alarm_id = store.add_alarm(OWNER, OWNER, time() - 1, "Чайник")
        store.claim_due(time())
        self.assertTrue((await conversation.snooze_alarm(OWNER, OWNER, alarm_id)).startswith(
            "😴 Отложил «Чайник»: напомню в "
        ))
        self.assertEqual(
            await conversation.snooze_alarm(OWNER, OWNER, alarm_id), "Этот будильник уже отложен или удалён."
        )

        await conversation.lists.change("todo", OWNER, "add", title="Слайды к защите")
        text = await conversation.morning_digest(OWNER, NOW)
        self.assertEqual(text.splitlines()[0], "🌅 Доброе утро! Сегодня чт 03.12.")
        self.assertIn("• 10:00–11:00 [Работа] Созвон", text)
        self.assertIn("• 18:30–20:00 [Семья] Ужин", text)
        self.assertIn("• Слайды к защите", text)
        self.assertIn("✉️ Непрочитанных писем: 3", text)
        self.assertNotIn(SECRET_TAIL, text)
        self.backend.chat.assert_not_awaited()
        self.backend.complete.assert_not_awaited()
        guest = await conversation.morning_digest(GUEST, NOW)
        self.assertNotIn("Созвон", guest, "без доступа календарь не попадает в сводку")
        self.assertNotIn("✉️", guest)

        reply = await conversation.digest(OWNER, OWNER)
        self.assertTrue(reply["digest_enabled"], "владелец получает сводку по умолчанию")
        self.assertEqual(
            await conversation.digest(OWNER, OWNER, False),
            {"result": "Утренняя сводка выключена.", "digest_enabled": False},
        )
        self.assertFalse((await conversation.digest(OWNER, OWNER))["digest_enabled"])

    async def test_clear_data_keeps_history_and_other_users(self) -> None:
        conversation = self.conversation(alarms=True)
        await conversation.lists.change("todo", OWNER, "add", title="Слайды")
        await conversation.lists.change("shopping", OWNER, "add", title="Молоко")
        await conversation.lists.change("shopping", GUEST, "add", title="Хлеб")
        self.runtime.alarm_store.add_alarm(OWNER, OWNER, time() + 600, "Чайник")
        self.runtime.repository.append_exchange(OWNER, OWNER, "Привет", "Здравствуй", time())
        self.assertEqual(
            await conversation.clear_data(OWNER, OWNER),
            "🧹 Очищено: дел — 1, покупок — 1, будильников — 1. История, настройки и подписки сохранены.",
        )
        self.assertEqual((await conversation.lists.list("shopping", OWNER)).items, [])
        self.assertEqual([item.title for item in (await conversation.lists.list("shopping", GUEST)).items], ["Хлеб"])
        self.assertEqual(len(self.runtime.repository.history(OWNER, OWNER, 10)), 2, "история не тронута")
        self.assertEqual(await conversation.clear_data(OWNER, -100), "Очистить списки можно в личном чате с ботом.")

    async def test_alarm_via_agent_and_reminder_tool_access(self) -> None:
        seen = {}

        async def chat(messages, tools=None):
            if len(messages) == 2:
                seen["tools"] = {tool["function"]["name"] for tool in tools}
                return tool_call("set_alarm", {"in_minutes": 5, "text": "Выключить чайник"})
            seen["tool"] = json.loads(messages[-1]["content"])
            return final("Поставил будильник.")

        self.backend.chat.side_effect = chat
        conversation = self.conversation(alarms=True)
        reply = await conversation.answer("Поставь будильник через 5 минут", OWNER, OWNER, progress=self.stages.append)
        self.assertEqual(reply, {"result": "Поставил будильник."})
        self.assertIn(Stage.ALARM, self.stages)
        self.assertTrue({"set_alarm", "get_alarms", "cancel_alarm", "set_event_reminders"} <= seen["tools"])
        self.assertTrue(seen["tool"]["ok"])
        alarms = self.runtime.alarm_store.list_alarms(OWNER)
        self.assertEqual([alarm.text for alarm in alarms], ["Выключить чайник"])

        guest_tools = {item["name"] for item in conversation.user_tools(GUEST).descriptors}
        self.assertIn("set_alarm", guest_tools)
        self.assertNotIn("set_event_reminders", guest_tools)
        self.assertIn("set_event_reminders", {
            item["name"] for item in self.conversation(demo_access=True, alarms=True).user_tools(GUEST).descriptors
        })

    async def test_scheduler_context_uses_configured_owner_and_notifier(self) -> None:
        self.runtime.model_client = await self.enterAsyncContext(httpx.AsyncClient())
        self.runtime.configure_assistant({
            "LLM_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "test-key",
            "BOT_TOKEN": "123456:test-token", "ASSISTANT_OWNER_ID": str(OWNER),
            "GOOGLE_SERVICE_ACCOUNT_JSON": base64.b64encode(json.dumps(ACCOUNT).encode()).decode(),
            "GOOGLE_CALENDAR_WORK_ID": WORK_ID, "GOOGLE_CALENDAR_FAMILY_ID": FAMILY_ID,
        })
        context = self.runtime.scheduler_context()
        self.assertIsNotNone(context.notifier)
        self.assertEqual(context.owner_id, OWNER)
        self.assertTrue(hasattr(context.calendar, "upcoming"))
        self.assertTrue(context.has_access(OWNER))
        self.assertFalse(context.has_access(GUEST))
