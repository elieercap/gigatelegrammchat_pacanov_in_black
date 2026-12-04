"""Кнопки из сообщений планировщика ядра совпадают с обработчиками Telegram-воркера."""

from unittest import TestCase

from gigatelegrammchat_pacanov_in_black.agent_protocol import (
    OPEN_TODAY_CALLBACK, open_day_button, postpone_callback, snooze_callback,
)
from gigatelegrammchat_pacanov_in_black.assistant_router import AssistantRequest
from gigatelegrammchat_pacanov_in_black.bot import (
    KEYBOARD_ACTIONS, AlarmSnooze, DigestToggle, EventPostpone, MenuAction, digest_keyboard, main_keyboard,
)

TOKEN = "Ab3_-" + "x" * 31


class ButtonFormatTests(TestCase):
    def test_core_buttons_match_bot_callbacks(self) -> None:
        self.assertEqual(snooze_callback(42), AlarmSnooze(alarm_id=42).pack())
        self.assertEqual(postpone_callback(TOKEN), EventPostpone(token=TOKEN).pack())
        self.assertEqual(EventPostpone.unpack(postpone_callback(TOKEN)).token, TOKEN)
        self.assertLessEqual(len(postpone_callback(TOKEN).encode()), 64, "лимит callback_data в Telegram")
        self.assertEqual(OPEN_TODAY_CALLBACK, MenuAction(action="today").pack())
        self.assertEqual(open_day_button("https://example.test/app")["web_app"], {"url": "https://example.test/app"})

    def test_digest_toggle_and_persistent_keyboard(self) -> None:
        toggle = digest_keyboard(True).inline_keyboard[-1][0]
        self.assertEqual(toggle.text, "🔕 Не присылать по утрам")
        self.assertFalse(DigestToggle.unpack(toggle.callback_data).enabled)
        self.assertTrue(DigestToggle.unpack(digest_keyboard(False).inline_keyboard[-1][0].callback_data).enabled)
        keyboard = main_keyboard()
        self.assertTrue(keyboard.is_persistent)
        self.assertEqual([button.text for row in keyboard.keyboard for button in row], list(KEYBOARD_ACTIONS))
        self.assertEqual(set(KEYBOARD_ACTIONS.values()), {"today", "mail", "todo", "shopping"})

    def test_new_core_actions_are_validated(self) -> None:
        user = {"user_id": 5, "chat_id": 5}
        self.assertEqual(AssistantRequest.validate_python({"action": "snooze_alarm", "alarm_id": 3, **user}).alarm_id, 3)
        self.assertEqual(AssistantRequest.validate_python({"action": "postpone_event", "token": TOKEN, **user}).token, TOKEN)
        self.assertIsNone(AssistantRequest.validate_python({"action": "digest", **user}).enabled)
        self.assertEqual(AssistantRequest.validate_python({"action": "clear_data", **user}).action, "clear_data")
        for bad in ({"action": "postpone_event", "token": "short", **user},
                    {"action": "snooze_alarm", "alarm_id": 0, **user},
                    {"action": "digest", "enabled": "yes", **user}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                AssistantRequest.validate_python(bad)
