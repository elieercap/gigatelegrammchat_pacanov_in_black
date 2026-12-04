import json
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from zoneinfo import ZoneInfo

from gigatelegrammchat_pacanov_in_black.agent_protocol import Stage
from gigatelegrammchat_pacanov_in_black.alarms import (
    MAX_ALARMS_PER_USER,
    POSTPONE_NAME,
    AlarmStore,
    Scheduler,
    SchedulerContext,
    UserAlarmTools,
)
from gigatelegrammchat_pacanov_in_black.google_calendar import Event
from gigatelegrammchat_pacanov_in_black.repository import SQLiteRepository

TZ = ZoneInfo("Asia/Yakutsk")
NOW = datetime(2026, 12, 3, 9, 0, tzinfo=TZ)  # четверг
OWNER, GUEST, STRANGER = 101, 202, 303


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.buttons: list[list[list[dict]] | None] = []
        self.result: bool | None = True

    async def send(self, chat_id: int, text: str, buttons: list[list[dict]] | None = None) -> bool | None:
        if self.result:
            self.sent.append((chat_id, text))
            self.buttons.append(buttons)
        return self.result


class FakeCalendar:
    def __init__(self) -> None:
        self.events: list[Event] = []

    async def upcoming(self, start: datetime, end: datetime) -> list[Event]:
        return [event for event in self.events if start <= event.start < end or event.all_day]


class MovableCalendar(FakeCalendar):
    async def prepare(self, name: str, arguments: dict) -> tuple[bool, str]:
        return True, "preview"


def event(event_id: str, minutes: int, title: str = "Созвон", calendar: str = "work", all_day: bool = False) -> Event:
    start = NOW + timedelta(minutes=minutes)
    return Event(calendar, event_id, title, start, start + timedelta(hours=1), all_day)


class AlarmTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database = directory / "assistant.sqlite3"
        self.repository = SQLiteRepository(self.database)
        self.repository.initialize()
        self.store = AlarmStore(self.repository)
        self.store.initialize()
        self.now = NOW
        self.tools = UserAlarmTools(self.store, OWNER, OWNER, reminders=True, now=lambda: self.now)
        self.notifier = FakeNotifier()
        self.calendar = FakeCalendar()
        self.demo = False
        self.clock = NOW.timestamp()
        self.scheduler = Scheduler(self.store, self.context, clock=lambda: self.clock)

    def context(self) -> SchedulerContext:
        return SchedulerContext(
            notifier=self.notifier, calendar=self.calendar, owner_id=OWNER,
            has_access=lambda user_id: self.demo or user_id == OWNER,
        )

    async def call(self, name: str, arguments: dict, tools: UserAlarmTools | None = None) -> tuple[dict, str]:
        result, report = await (tools or self.tools).call(name, arguments)
        return json.loads(result), report

    async def test_set_alarm_parses_time_date_and_minutes(self) -> None:
        data, report = await self.call("set_alarm", {"time": "07:00"})
        self.assertEqual(data["when"], "пт 04.12 07:00", "утреннее время уже прошло — завтра")
        self.assertEqual(report, f"⏰ Будильник #{data['alarm_id']} поставлен на пт 04.12 07:00.")
        data, _ = await self.call("set_alarm", {"time": "21:30", "text": "Выпить таблетку"})
        self.assertEqual(data["when"], "чт 03.12 21:30")
        data, _ = await self.call("set_alarm", {"in_minutes": 5})
        self.assertEqual(data["when"], "чт 03.12 09:05")
        data, report = await self.call("set_alarm", {"time": "08:00", "date": "2026-12-01"})
        self.assertFalse(data["ok"])
        self.assertIn("уже прошло", report)
        data, report = await self.call("set_alarm", {})
        self.assertFalse(data["ok"])

        data, report = await self.call("get_alarms", {})
        self.assertEqual([alarm["when"] for alarm in data["alarms"]],
                         ["чт 03.12 09:05", "чт 03.12 21:30", "пт 04.12 07:00"])
        self.assertIn("Выпить таблетку", report)
        self.assertEqual(self.tools.stage("set_alarm"), Stage.ALARM)
        self.assertNotIn("Выпить таблетку".encode(), self.database.read_bytes(), "текст зашифрован")

    async def test_cancel_only_own_alarm_and_limit(self) -> None:
        data, _ = await self.call("set_alarm", {"in_minutes": 10})
        stranger = UserAlarmTools(self.store, STRANGER, STRANGER, reminders=False, now=lambda: self.now)
        result, report = await self.call("cancel_alarm", {"alarm_id": data["alarm_id"]}, stranger)
        self.assertFalse(result["ok"])
        result, report = await self.call("cancel_alarm", {"alarm_id": data["alarm_id"]})
        self.assertTrue(result["ok"])
        self.assertEqual(report, f"Будильник #{data['alarm_id']} отменён.")
        for _ in range(MAX_ALARMS_PER_USER):
            await self.call("set_alarm", {"in_minutes": 30})
        result, report = await self.call("set_alarm", {"in_minutes": 30})
        self.assertFalse(result["ok"])
        self.assertIn(str(MAX_ALARMS_PER_USER), report)

    async def test_reminder_tool_only_with_calendar_access(self) -> None:
        names = {tool["name"] for tool in self.tools.descriptors}
        self.assertIn("set_event_reminders", names)
        guest = UserAlarmTools(self.store, GUEST, GUEST, reminders=False)
        self.assertNotIn("set_event_reminders", {tool["name"] for tool in guest.descriptors})

    async def test_alarm_fires_once_at_its_time(self) -> None:
        await self.call("set_alarm", {"in_minutes": 5, "text": "Позвонить маме"})
        self.clock = (NOW + timedelta(minutes=4)).timestamp()
        await self.scheduler.send_alarms(self.context(), self.clock)
        self.assertEqual(self.notifier.sent, [])
        self.clock = (NOW + timedelta(minutes=5, seconds=10)).timestamp()
        await self.scheduler.send_alarms(self.context(), self.clock)
        await self.scheduler.send_alarms(self.context(), self.clock + 15)
        self.assertEqual(self.notifier.sent, [(OWNER, "⏰ Будильник: Позвонить маме (09:05)")])
        data, _ = await self.call("get_alarms", {})
        self.assertEqual(data["alarms"], [])

    async def test_temporary_failure_retries_and_permanent_failure_does_not(self) -> None:
        await self.call("set_alarm", {"in_minutes": 1})
        self.clock = (NOW + timedelta(minutes=1)).timestamp()
        self.notifier.result = None
        await self.scheduler.send_alarms(self.context(), self.clock)
        self.notifier.result = True
        await self.scheduler.send_alarms(self.context(), self.clock + 15)
        self.assertEqual(len(self.notifier.sent), 1)

        await self.call("set_alarm", {"in_minutes": 2})
        self.clock = (NOW + timedelta(minutes=2)).timestamp()
        self.notifier.result = False
        await self.scheduler.send_alarms(self.context(), self.clock)
        self.notifier.result = True
        await self.scheduler.send_alarms(self.context(), self.clock + 15)
        self.assertEqual(len(self.notifier.sent), 1)

    async def test_event_reminders_hour_and_30_minutes_before_without_duplicates(self) -> None:
        self.calendar.events = [
            event("soon", 20, "Созвон с командой"),
            event("later", 60, "Обед"),
            event("far", 90, "Ужин"),
            event("allday", 0, "Отпуск", "family", all_day=True),
        ]
        await self.scheduler.send_event_reminders(self.context(), self.clock)
        await self.scheduler.send_event_reminders(self.context(), self.clock + 60)
        self.assertEqual(self.notifier.sent, [
            (OWNER, "🔔 Через 20 мин: [Работа] «Созвон с командой», чт 03.12 09:20–10:20"),
            (OWNER, "🔔 Через час: [Работа] «Обед», чт 03.12 10:00–11:00"),
        ])
        # За 30 минут до «Обеда» приходит второе напоминание, но только одно.
        self.clock += 30 * 60
        await self.scheduler.send_event_reminders(self.context(), self.clock)
        await self.scheduler.send_event_reminders(self.context(), self.clock + 60)
        self.assertEqual(self.notifier.sent[2:], [
            (OWNER, "🔔 Через 30 мин: [Работа] «Обед», чт 03.12 10:00–11:00"),
            (OWNER, "🔔 Через час: [Работа] «Ужин», чт 03.12 10:30–11:30"),
        ])
        # Перенос события на другое время даёт новое напоминание.
        self.calendar.events = [event("soon", 55, "Созвон с командой")]
        await self.scheduler.send_event_reminders(self.context(), self.clock + 120)
        self.assertEqual(len(self.notifier.sent), 5)

    async def test_subscriptions_follow_access_rules(self) -> None:
        self.calendar.events = [event("e1", 10, "Ужин", "family")]
        self.store.set_reminders(OWNER, OWNER, False)
        self.store.set_reminders(GUEST, GUEST, True)
        await self.scheduler.send_event_reminders(self.context(), self.clock)
        self.assertEqual(self.notifier.sent, [], "владелец выключил, у гостя нет доступа")
        self.demo = True
        await self.scheduler.send_event_reminders(self.context(), self.clock + 60)
        self.assertEqual([chat for chat, _ in self.notifier.sent], [GUEST])

    async def test_set_event_reminders_tool_and_delete_user(self) -> None:
        data, report = await self.call("set_event_reminders", {"enabled": False})
        self.assertTrue(data["ok"])
        self.assertEqual(report, "Напоминания о событиях выключены.")
        self.assertEqual(self.store.reminder_settings(), {OWNER: (OWNER, False)})
        await self.call("set_alarm", {"in_minutes": 5})
        self.repository.delete_user(OWNER)
        self.assertEqual(self.store.reminder_settings(), {})
        self.assertEqual(self.store.list_alarms(OWNER), [])

    async def test_tick_skips_without_notifier(self) -> None:
        await self.call("set_alarm", {"in_minutes": 1})
        self.clock = (NOW + timedelta(minutes=2)).timestamp()
        scheduler = Scheduler(self.store, lambda: None, clock=lambda: self.clock)
        await scheduler.tick()
        await self.scheduler.tick()
        self.assertEqual(len(self.notifier.sent), 1)

    async def test_alarm_message_has_snooze_button_and_snooze_rearms_once(self) -> None:
        data, _ = await self.call("set_alarm", {"in_minutes": 5, "text": "Чайник"})
        alarm_id = data["alarm_id"]
        self.clock = (NOW + timedelta(minutes=5)).timestamp()
        await self.scheduler.send_alarms(self.context(), self.clock)
        self.assertEqual(self.notifier.buttons, [[[
            {"text": "😴 Отложить на 10 мин", "callback_data": f"snooze:{alarm_id}"},
        ]]])
        self.assertIsNone(self.store.snooze(STRANGER, alarm_id, self.clock + 600), "чужой будильник")
        snoozed = self.store.snooze(OWNER, alarm_id, self.clock + 600)
        self.assertEqual((snoozed.id, snoozed.text), (alarm_id, "Чайник"))
        self.assertIsNone(self.store.snooze(OWNER, alarm_id, self.clock + 900), "второе нажатие не создаёт копию")
        await self.scheduler.send_alarms(self.context(), self.clock + 599)
        self.assertEqual(len(self.notifier.sent), 1)
        await self.scheduler.send_alarms(self.context(), self.clock + 600)
        self.assertEqual([text for _, text in self.notifier.sent],
                         ["⏰ Будильник: Чайник (09:05)", "⏰ Будильник: Чайник (09:15)"])

    async def test_reminder_buttons_open_day_and_postpone(self) -> None:
        self.calendar.events = [event("soon", 20, "Созвон")]
        await self.scheduler.send_event_reminders(self.context(), self.clock)
        self.assertEqual(self.notifier.buttons[-1], [[{"text": "📅 План на сегодня", "callback_data": "menu:today"}]])

        self.calendar = MovableCalendar()
        self.calendar.events = [event("other", 25, "Ужин", "family"), Event(
            "work", "series", "Планёрка", NOW + timedelta(minutes=10), NOW + timedelta(minutes=25), False, True,
        )]
        context = SchedulerContext(
            notifier=self.notifier, calendar=self.calendar, owner_id=OWNER, has_access=lambda user_id: True,
            webapp_url="https://example.test/app",
        )
        await self.scheduler.send_event_reminders(context, self.clock + 60)
        by_text = dict(zip((text for _, text in self.notifier.sent[1:]), self.notifier.buttons[1:]))
        series = by_text["🔔 Через 9 мин: [Работа] «Планёрка», чт 03.12 09:10–09:25"]
        self.assertEqual(series, [[{"text": "📱 Открыть «Мой день»", "web_app": {"url": "https://example.test/app"}}]],
                         "повторяющееся событие не переносится кнопкой")
        dinner = by_text["🔔 Через 24 мин: [Семья] «Ужин», чт 03.12 09:25–10:25"]
        self.assertEqual(dinner[1][0]["text"], "⏩ Перенести на 15 мин")
        token = dinner[1][0]["callback_data"].removeprefix("postpone:")
        self.assertEqual(len(token), 36)
        self.assertIsNone(self.repository.take_confirmation(token, GUEST, GUEST, self.clock), "токен чужой")
        self.assertEqual(
            self.repository.take_confirmation(token, OWNER, OWNER, self.clock),
            (POSTPONE_NAME, {"event_id": "family:other", "date": "2026-12-03", "start_time": "09:40"}),
        )

    async def test_morning_digest_once_a_day_from_8(self) -> None:
        built: list[int] = []

        async def digest(user_id: int) -> str:
            built.append(user_id)
            return f"Сводка для {user_id}"

        context = SchedulerContext(
            notifier=self.notifier, calendar=self.calendar, owner_id=OWNER, has_access=lambda user_id: True,
            digest=digest,
        )
        morning = datetime(2026, 12, 4, 7, 59, tzinfo=TZ).timestamp()
        await self.scheduler.send_digests(context, morning)
        self.assertEqual(self.notifier.sent, [], "до 8:00 сводки нет")
        await self.scheduler.send_digests(context, morning + 60)
        await self.scheduler.send_digests(context, morning + 120)
        self.assertEqual(self.notifier.sent, [(OWNER, f"Сводка для {OWNER}")])
        self.assertEqual(self.notifier.buttons, [[[{"text": "📅 План на сегодня", "callback_data": "menu:today"}]]])

        self.store.set_digest(GUEST, GUEST, True)
        self.store.set_digest(OWNER, OWNER, False)
        self.notifier.result = None
        await self.scheduler.send_digests(context, morning + 180)
        self.notifier.result = True
        await self.scheduler.send_digests(context, morning + 240)
        self.assertEqual(self.notifier.sent[1:], [(GUEST, f"Сводка для {GUEST}")], "повтор после сбоя, один раз")
        next_day = datetime(2026, 12, 5, 8, 30, tzinfo=TZ).timestamp()
        await self.scheduler.send_digests(context, next_day)
        self.assertEqual([chat for chat, _ in self.notifier.sent], [OWNER, GUEST, GUEST])
        await self.scheduler.send_digests(context, datetime(2026, 12, 6, 11, 0, tzinfo=TZ).timestamp())
        self.assertEqual(len(self.notifier.sent), 3, "после 11:00 вчерашнюю сводку не догоняем")
        self.repository.delete_user(GUEST)
        self.assertEqual(self.store.digest_settings(), {OWNER: (OWNER, False)})

    async def test_clear_removes_only_own_lists_and_alarms(self) -> None:
        self.repository.add_list_items("todo", OWNER, ["Слайды", "Демо"])
        self.repository.add_list_items("shopping", OWNER, ["Молоко"])
        self.repository.add_list_items("todo", GUEST, ["Чужое дело"])
        await self.call("set_alarm", {"in_minutes": 5})
        await self.call("set_alarm", {"in_minutes": 1})
        self.clock = (NOW + timedelta(minutes=1)).timestamp()
        await self.scheduler.send_alarms(self.context(), self.clock)
        self.store.set_reminders(OWNER, OWNER, True)
        guest_alarm = self.store.add_alarm(GUEST, GUEST, self.clock + 600, "Чужой")

        self.assertEqual(self.repository.clear_lists(OWNER), {"todo": 2, "shopping": 1})
        self.assertEqual(self.store.clear(OWNER), 1, "считаются только несработавшие")
        self.assertEqual(self.store.list_alarms(OWNER), [])
        self.assertEqual([alarm.id for alarm in self.store.list_alarms(GUEST)], [guest_alarm])
        self.assertEqual(self.repository.list_items("todo", GUEST, 10, 0)[1], 1)
        self.assertEqual(self.repository.list_items("todo", OWNER, 10, 0), ([], 0))
        self.assertEqual(self.store.reminder_settings(), {OWNER: (OWNER, True)}, "подписки остаются")
