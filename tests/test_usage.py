import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx

from gigatelegrammchat_pacanov_in_black.assistant import AssistantService
from gigatelegrammchat_pacanov_in_black.assistant_router import AnswerRequest, perform_action
from gigatelegrammchat_pacanov_in_black.backends import BackendConfig, LLMBackend
from gigatelegrammchat_pacanov_in_black.conversation import ConversationService
from gigatelegrammchat_pacanov_in_black.repository import SQLiteRepository
from gigatelegrammchat_pacanov_in_black.usage import ActivityEvent, record_model_call, track_activity


class UsageTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(TemporaryDirectory())) / "assistant.sqlite3"
        self.repository = SQLiteRepository(self.path)
        self.repository.initialize()

    async def test_real_completion_reports_usage_and_safe_activity(self) -> None:
        user_id = 123456789012

        async def handler(request):
            return httpx.Response(200, json={
                "id": "test", "object": "chat.completion", "created": 0, "model": "actual/model",
                "choices": [{
                    "index": 0, "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "Готово."},
                }],
                "usage": {
                    "prompt_tokens": 21, "completion_tokens": 4, "total_tokens": 25,
                    "prompt_tokens_details": {"cached_tokens": 13},
                },
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            config = BackendConfig.from_env({"OPENROUTER_API_KEY": "test"})
            service = ConversationService(AssistantService(LLMBackend(config, client)), self.repository)
            reply = await perform_action(
                AnswerRequest(action="answer", text="Личная заметка 9608", user_id=user_id, chat_id=user_id),
                service,
            )
        self.assertEqual(reply["result"], "Готово.")

        fresh_repository = SQLiteRepository(self.path)
        fresh_repository.initialize()
        report = fresh_repository.usage_report(user_query=str(user_id))
        self.assertEqual(report["telegram_user_count"], 1)
        user, = report["users"]
        self.assertEqual(user["telegram_user_id"], str(user_id))
        self.assertEqual((user["input_tokens"], user["cached_tokens"], user["output_tokens"]), (21, 13, 4))
        model, = user["models"]
        self.assertEqual((model["provider"], model["model"], model["calls"]), ("openrouter", "actual/model", 1))
        self.assertEqual({event["action"] for event in report["events"]}, {"answer", "chat"})
        self.assertNotIn("Личная заметка", str(report))
        self.assertNotIn(str(user_id).encode(), self.path.read_bytes())

    async def test_admin_test_usage_is_attributed_without_adding_telegram_registrations(self) -> None:
        async with track_activity(self.repository, "admin_test", "answer", 10):
            record_model_call("openrouter", "demo/model", "chat", {"input_tokens": 11, "output_tokens": 1})
        async with track_activity(self.repository, "admin_test", "answer"):
            record_model_call("gigachat", "demo/image", "ocr", status="error")
        for user_id in (20, 30):
            self.repository.record_activity(ActivityEvent("telegram", "start", user_id=user_id))

        report = self.repository.usage_report(limit=1, offset=1)
        self.assertEqual(report["telegram_user_count"], 2)
        self.assertEqual(report["matched_user_count"], 3)
        self.assertEqual(report["total_requests"], 4)
        self.assertEqual(report["input_tokens"], 11)
        self.assertEqual([user["telegram_user_id"] for user in report["users"]], ["20"])
        self.assertEqual(report["unattributed"]["models"][0]["successful_calls"], 0)
        self.assertTrue(any(event["status"] == "error" for event in report["events"]))

        tested_user = self.repository.usage_report(user_query="10")["users"][0]
        self.assertFalse(tested_user["registered"])
        self.assertEqual(tested_user["input_tokens"], 11)

    async def test_deleted_users_are_not_recreated_by_inflight_usage(self) -> None:
        async with track_activity(self.repository, "telegram", "answer", 10):
            record_model_call("openrouter", "demo/model", "chat", {"input_tokens": 11, "output_tokens": 1})
            self.repository.delete_user(10)

        report = self.repository.usage_report()
        self.assertEqual(report["telegram_user_count"], 0)
        self.assertEqual(report["input_tokens"], 0)
        self.assertEqual(report["events"], [])

    def test_usage_charts_use_yakutsk_days_and_filter_model_calls_by_user(self) -> None:
        tz = ZoneInfo("Asia/Yakutsk")

        def instant(value):
            return datetime.fromisoformat(value).replace(tzinfo=tz).timestamp()

        def add_model(value, provider, *, user_id=42, inputs=None, cached=None, outputs=None):
            at = instant(value)
            source = "telegram" if user_id is not None else "admin_test"
            self.repository.record_activity(
                ActivityEvent(source, "answer", user_id=user_id, at=at),
                [ActivityEvent(
                    source, "chat", "error" if inputs is None else "ok", user_id,
                    provider=provider, model="actual/model", at=at,
                    input_tokens=inputs, cached_tokens=cached, output_tokens=outputs,
                )],
            )

        add_model("2026-11-03T23:59", "openrouter", inputs=100)
        add_model("2026-11-26T23:59", "gigachat", inputs=13)
        add_model("2026-11-27T00:00", "openrouter", inputs=20, cached=12, outputs=4)
        add_model("2026-12-03T00:10", "openrouter")
        add_model("2026-12-03T05:10", "gigachat", user_id=None, inputs=9, outputs=3)
        add_model("2026-12-04T00:00", "openrouter", inputs=200)
        self.repository.record_activity(ActivityEvent(
            "system", "provider_changed", provider="gigachat", at=instant("2026-12-03T10:00"),
        ))

        reopened = SQLiteRepository(self.path)
        reopened.initialize()
        with patch("gigatelegrammchat_pacanov_in_black.repository.time", return_value=instant("2026-12-03T12:00")):
            weekly = reopened.usage_report()
            monthly = reopened.usage_report(days=30)
            selected = reopened.usage_report(user_query="42", offset=25)
            missing = reopened.usage_report(user_query="99")
            reopened.delete_user(42)
            after_deletion = reopened.usage_report()

        self.assertEqual(weekly["days"], 7)
        self.assertEqual(len(weekly["series"]), 7)
        self.assertEqual(weekly["series"][0], {
            "date": "2026-11-27", "input_tokens": 20, "cached_tokens": 12, "output_tokens": 4, "calls": 1,
        })
        self.assertEqual(weekly["series"][1]["calls"], 0)
        self.assertEqual(weekly["series"][-1], {
            "date": "2026-12-03", "input_tokens": 9, "cached_tokens": 0, "output_tokens": 3, "calls": 2,
        })
        self.assertEqual(weekly["providers"], [{"provider": "openrouter", "calls": 2},
                                               {"provider": "gigachat", "calls": 1}])
        self.assertEqual(monthly["days"], 30)
        self.assertEqual(len(monthly["series"]), 30)
        self.assertEqual(monthly["series"][0]["date"], "2026-11-04")
        self.assertEqual(sum(point["input_tokens"] for point in monthly["series"]), 42)
        self.assertEqual(selected["users"], [])
        self.assertEqual(selected["providers"], [{"provider": "openrouter", "calls": 2}])
        self.assertEqual(selected["series"][-1]["calls"], 1)
        self.assertEqual(selected["series"][-1]["input_tokens"], 0)
        self.assertEqual(missing["providers"], [])
        self.assertTrue(all(point["calls"] == 0 for point in missing["series"]))
        self.assertEqual(after_deletion["providers"], [{"provider": "gigachat", "calls": 1}])

    def test_existing_database_without_telemetry_starts_with_empty_charts(self) -> None:
        self.repository.add_list_items("todo", 42, ["Существующая задача"])
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.executescript(
                "DROP TABLE activity_events; DROP TABLE model_usage; DROP TABLE usage_subjects;"
            )

        reopened = SQLiteRepository(self.path)
        reopened.initialize()
        report = reopened.usage_report(days=30)
        items, _ = reopened.list_items("todo", 42, 10, 0)
        self.assertEqual(items[0].title, "Существующая задача")
        self.assertEqual(report["telegram_user_count"], 0)
        self.assertEqual(report["providers"], [])
        self.assertEqual(len(report["series"]), 30)
        self.assertTrue(all(point["calls"] == 0 for point in report["series"]))
