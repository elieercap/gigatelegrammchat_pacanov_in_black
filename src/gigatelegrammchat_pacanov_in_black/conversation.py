"""Сессии, настройки и права пользователей Telegram."""

import asyncio
import json
import logging
import secrets
from dataclasses import asdict
from datetime import datetime
from sqlite3 import Error as SQLiteError
from time import time

from openai import APIError
from openai.types.chat import ChatCompletionMessageParam

from .alarms import POSTPONE_NAME, TZ, WEEKDAYS_SHORT, AlarmStore, UserAlarmTools, UserToolset
from .guardrails import check_answer, check_request, refuse
from .agent_protocol import (
    CALENDAR_CONNECTION_KEY, GOOGLE_INTEGRATIONS, REPLY_BUTTON_TOOL, SNOOZE_MINUTES,
    GoogleIntegration, ListKind, ListOperation, Progress, Stage,
)
from .assistant import AssistantService, CalendarProposal, ReplyButtons
from .calendar_mcp import CalendarMCP, MCPError
from .gmail import GmailMailTools
from .google_calendar import CalendarTools, PersonalGoogleCalendar
from .google_oauth import GoogleOAuth
from .repository import SQLiteRepository
from .list_service import LIST_NAMES, ListService, UserListTools

CONFIRMATION_TTL = 600
REPLY_OPTIONS_TTL = 24 * 60 * 60
RECENT_HISTORY_MESSAGES = 24
RECENT_HISTORY_CHARS = 36_000
MAX_RECENT_MESSAGE_CHARS = 8_000
COMPACTION_BATCH = 24
MIN_COMPACTION_BATCH = 12
SUMMARY_TIMEOUT = 7
logger = logging.getLogger(__name__)


class TelegramAccessDenied(Exception):
    """Действие недоступно пользователю в этом чате."""


class ConversationService:
    def __init__(
        self,
        assistant: AssistantService,
        repository: SQLiteRepository,
        owner_id: int | None = None,
        *,
        admin_ids: frozenset[int] = frozenset(),
        user_locks: tuple[asyncio.Lock, ...] | None = None,
        demo_access: bool = False,
        gmail_owner_id: int | None = None,
        google_oauth: GoogleOAuth | None = None,
        alarms: AlarmStore | None = None,
    ):
        self.assistant = assistant
        self.repository = repository
        self.lists = ListService(repository)
        self.owner_id = owner_id
        # Демо-режим для жюри: календари и почта демо-аккаунта доступны всем в личном чате.
        self.demo_access = demo_access
        self.gmail_owner_id = gmail_owner_id
        self.google_oauth = google_oauth
        self.alarms = alarms
        self.admin_ids = admin_ids
        self.user_locks = user_locks or tuple(asyncio.Lock() for _ in range(64))
        self.confirmation_prefix = secrets.token_urlsafe(9)

    def has_personal_access(self, user_id: int) -> bool:
        """Календари и почта владельца: только владельцу или всем в демо-режиме."""
        return self.demo_access or (self.owner_id is not None and user_id == self.owner_id)

    def has_mail_access(self, user_id: int) -> bool:
        if self.gmail_owner_id is not None:
            return user_id == self.gmail_owner_id
        return self.has_personal_access(user_id)

    async def unread_mail(self, user_id: int, chat_id: int, limit: int, *, important: bool = False) -> str:
        if chat_id != user_id:
            raise TelegramAccessDenied("Почта доступна только пользователям с доступом в личном чате.")
        personal_mail = await self.linked_gmail(user_id)
        if personal_mail is None:
            has_access = self.has_mail_access(user_id)
            if self.google_oauth is not None and not (has_access and self.assistant.has_mail):
                return "Чтобы подключить личную почту, отправь /gmail."
            if not has_access:
                raise TelegramAccessDenied("Почта доступна только пользователям с доступом в личном чате.")
            result = await self.assistant.unread_mail(limit, important=important)
        else:
            result = await self.assistant.unread_mail(limit, important=important, personal_mail=personal_mail)
        return check_answer(result) if important else result

    async def linked_gmail(self, user_id: int) -> GmailMailTools | None:
        if self.google_oauth is None:
            return None
        return await asyncio.to_thread(self.google_oauth.mail_for, user_id)

    async def calendar_for(self, user_id: int) -> CalendarMCP | CalendarTools | None:
        if self.google_oauth is not None:
            personal = await asyncio.to_thread(self.google_oauth.calendar_for, user_id)
            if personal is not None:
                return personal
        if self.has_personal_access(user_id):
            return getattr(self.assistant, "calendar", None)
        return None

    async def begin_google(
        self, user_id: int, chat_id: int, integration: GoogleIntegration, bot_username: str,
    ) -> dict[str, object]:
        if user_id != chat_id:
            raise TelegramAccessDenied("Подключение Google доступно в личном чате с ботом.")
        name = GOOGLE_INTEGRATIONS[integration]
        if self.google_oauth is None:
            return {"result": f"Подключение «{name}» через Telegram пока не настроено."}
        url = await asyncio.to_thread(self.google_oauth.begin, user_id, integration, bot_username)
        return {"result": f"Подтверди доступ к «{name}» в Google и вернись в этот чат. Ссылка действует 10 минут.", "url": url}

    async def confirm_google(self, user_id: int, chat_id: int, integration: GoogleIntegration, receipt: str) -> str:
        if user_id != chat_id:
            raise TelegramAccessDenied("Подключение Google доступно в личном чате с ботом.")
        async with self.lock_for(user_id):
            ok = self.google_oauth is not None and await asyncio.to_thread(
                self.google_oauth.confirm, user_id, integration, receipt,
            )
        if not ok:
            return f"Ссылка подтверждения недействительна или истекла. Отправь /{integration}, чтобы начать заново."
        if integration == "gmail":
            return "Gmail подключён. Команда /mail покажет непрочитанные письма."
        return "Google Календарь подключён. Команды /today и /week покажут расписание."

    def user_tools(self, user_id: int, *, personal_calendar: PersonalGoogleCalendar | None = None) -> UserListTools | UserToolset:
        """Списки пользователя, а при подключённом планировщике ещё и будильники."""
        lists = UserListTools(self.lists, user_id)
        if self.alarms is None:
            return lists
        shared_calendar = getattr(self.assistant, "calendar", None)
        reminders = personal_calendar is not None or (self.has_personal_access(user_id) and hasattr(shared_calendar, "upcoming"))
        # В личном чате Telegram chat_id совпадает с user_id.
        return UserToolset(lists, UserAlarmTools(self.alarms, user_id, user_id, reminders=reminders))

    def lock_for(self, user_id: int) -> asyncio.Lock:
        return self.user_locks[user_id % len(self.user_locks)]

    async def answer(
        self, text: str, user_id: int | None, chat_id: int | None, *, progress: Progress | None = None
    ) -> dict[str, object]:
        # Запросы вне задач ассистента отклоняются до вызова модели (см. guardrails.py).
        if (category := check_request(text)) is not None:
            return {"result": refuse(category)}
        if user_id is None or chat_id != user_id:
            return {"result": check_answer(await self.assistant.answer(text))}
        async with self.lock_for(user_id):
            return await self._answer_private(text, user_id, progress)

    async def answer_photo(
        self, image: bytes, mime_type: str, caption: str, user_id: int, chat_id: int, *,
        progress: Progress | None = None,
    ) -> dict[str, object]:
        if user_id != chat_id:
            raise TelegramAccessDenied("Распознавание фото доступно в личном чате с ботом.")
        async with self.lock_for(user_id):
            if progress is not None:
                progress(Stage.OCR)
            async with asyncio.timeout(32):
                recognized = await self.assistant.recognize_image(image, mime_type)
            if not recognized:
                return {"result": "На фото не удалось разобрать текст. Попробуй отправить более чёткий снимок."}
            # Подпись пользователя отделена от текста, извлечённого из изображения.
            text = json.dumps(
                {"подпись пользователя": caption, "OCR-текст фотографии": recognized},
                ensure_ascii=False,
            )
            if caption:
                if (category := check_request(caption)) is not None:
                    return {"result": refuse(category)}
                return await self._answer_private(text, user_id, progress)
            result = f"Текст с фото:\n{recognized}"
            await self._save_exchange(user_id, text, result)
            return {"result": result}

    async def _answer_private(
        self, text: str, user_id: int, progress: Progress | None
    ) -> dict[str, object]:
        if progress is not None:
            progress(Stage.CONTEXT)
        context = await asyncio.to_thread(
            self.repository.chat_context, user_id, user_id, time(),
            RECENT_HISTORY_MESSAGES, COMPACTION_BATCH, MIN_COMPACTION_BATCH,
        )
        memory = context.summary
        if context.through_id is not None:
            try:
                async with asyncio.timeout(SUMMARY_TIMEOUT):
                    summary = await self.assistant.summarize_memory(
                        memory, _history_messages(context.older, 1_500)
                    )
                if summary:
                    await asyncio.to_thread(
                        self.repository.compact_context, user_id, user_id, context.through_id, summary
                    )
                    memory = summary
            except (APIError, TimeoutError, SQLiteError):
                logger.warning("Не удалось свернуть ранний контекст личного чата.")
        history = _recent_history(context.recent)
        calendar = await self.calendar_for(user_id)
        personal_calendar = calendar if isinstance(calendar, PersonalGoogleCalendar) else None
        allow_calendar = personal_calendar is not None or self.has_personal_access(user_id)
        options = {}
        if personal_calendar is not None:
            options["personal_calendar"] = personal_calendar
        if personal_calendar is not None or self.gmail_owner_id is not None:
            options["allow_mail"] = self.has_mail_access(user_id)
        if personal_mail := await self.linked_gmail(user_id):
            options.update(allow_mail=True, personal_mail=personal_mail)
        result, proposal = await self.assistant.respond(
            text, lists=self.user_tools(user_id, personal_calendar=personal_calendar), allow_calendar=allow_calendar,
            history=history, memory=memory, progress=progress, **options,
        )
        if not isinstance(proposal, CalendarProposal):
            # Текст подтверждения календаря формирует код, остальное — модель: проверяем на код.
            checked = check_answer(result)
            if checked != result:
                result, proposal = checked, None
        response: dict[str, object] = {"result": result}
        if isinstance(proposal, CalendarProposal) and allow_calendar:
            confirmation_id = self.confirmation_prefix + secrets.token_urlsafe(18)
            now = time()
            arguments = dict(proposal.arguments)
            if personal_calendar is not None:
                arguments[CALENDAR_CONNECTION_KEY] = personal_calendar.connection_id
            await asyncio.to_thread(
                self.repository.store_confirmation,
                confirmation_id, user_id, user_id, proposal.name,
                arguments, now + CONFIRMATION_TTL, now,
            )
            response["confirmation_id"] = confirmation_id
        elif isinstance(proposal, ReplyButtons):
            choice_id = secrets.token_urlsafe(27)
            now = time()
            await asyncio.to_thread(
                self.repository.store_confirmation,
                choice_id, user_id, user_id, REPLY_BUTTON_TOOL,
                {"message": proposal.message, "options": proposal.options, "source": text[:2_000]},
                now + REPLY_OPTIONS_TTL, now,
            )
            response["reply_buttons"] = {"id": choice_id, "options": proposal.options}
        await self._save_exchange(user_id, text, result)
        return response

    async def choose_reply(
        self, choice_id: str, option: int, user_id: int, chat_id: int, *, progress: Progress | None = None
    ) -> dict[str, object]:
        if user_id != chat_id:
            raise TelegramAccessDenied("Кнопки доступны в личном чате с ботом.")
        async with self.lock_for(user_id):
            selection = await asyncio.to_thread(
                self.repository.take_reply_option, choice_id, user_id, chat_id, option, time()
            )
            if selection is None:
                return {"result": "Кнопка больше недоступна. Можно ответить сообщением."}
            message, choice, source = selection
            data = {"выбранная кнопка": choice, "сообщение с кнопками": message}
            if source:
                data["исходная просьба"] = source
            text = json.dumps(data, ensure_ascii=False)
            try:
                return await self._answer_private(text, user_id, progress)
            except (APIError, TimeoutError):
                logger.warning("Модель недоступна после выбора варианта ответа.")
                result = "Выбор сохранён. Сейчас не удалось продолжить разговор."
                await asyncio.to_thread(
                    self.repository.append_exchange, user_id, user_id, text, result, time()
                )
                return {"result": result}

    async def _save_exchange(self, user_id: int, text: str, result: str) -> None:
        try:
            await asyncio.to_thread(
                self.repository.append_exchange, user_id, user_id, text, result, time()
            )
        except SQLiteError:
            logger.warning("Не удалось сохранить ответ в историю.")

    async def transcribe(self, audio: bytes) -> str:
        return await self.assistant.transcribe(audio)

    async def personal_list(
        self, kind: ListKind, user_id: int, chat_id: int, operation: ListOperation, *,
        page: int, title: str = "", item_id: int = 0,
    ) -> dict[str, object]:
        if user_id != chat_id:
            raise TelegramAccessDenied(f"{LIST_NAMES[kind]} доступен в личном чате с ботом.")
        async with self.lock_for(user_id):
            message = ""
            if operation != "list":
                change = await self.lists.change(kind, user_id, operation, title=title, item_id=item_id)
                message = change.message
            selection = await self.lists.list(kind, user_id, 1 if operation == "add" else page)
        return {"result": message, **asdict(selection)}

    async def user_settings(
        self, user_id: int, chat_id: int, show_transcript: bool | None = None
    ) -> dict[str, str | bool]:
        if user_id != chat_id:
            raise TelegramAccessDenied("Настройки доступны в личном чате с ботом.")
        async with self.lock_for(user_id):
            if show_transcript is None:
                show_transcript = await asyncio.to_thread(self.repository.show_transcript, user_id)
                result = "Настройки пользователя"
            else:
                await asyncio.to_thread(self.repository.set_show_transcript, user_id, show_transcript)
                result = "Настройки сохранены."
        return {
            "result": result,
            "show_transcript": show_transcript,
            "is_admin": user_id in self.admin_ids,
        }

    async def admin_status(self, user_id: int, chat_id: int) -> str:
        if user_id != chat_id or user_id not in self.admin_ids:
            raise TelegramAccessDenied("Доступ к администрированию ограничен.")
        status = await asyncio.to_thread(self.repository.status, time())
        return (
            "Администрирование\n"
            "База данных доступна.\n"
            f"Пользователи: {status['users']}\n"
            f"Сессии: {status['sessions']}\n"
            f"Сообщения: {status['messages']}\n"
            f"Ожидающие подтверждения: {status['pending_confirmations']}\n"
            f"Покупки: {status['shopping_items']}\n"
            f"Дела: {status['todo_items']}"
        )

    async def resolve(
        self, action: str, confirmation_id: str, user_id: int, chat_id: int
    ) -> str:
        unavailable = "Подтверждение недоступно или уже обработано."
        if user_id != chat_id:
            return unavailable
        if not confirmation_id.startswith(self.confirmation_prefix):
            return unavailable
        async with self.lock_for(user_id):
            calendar = await self.calendar_for(user_id)
            if calendar is None and not self.has_personal_access(user_id):
                return unavailable
            pending = await asyncio.to_thread(
                self.repository.take_confirmation, confirmation_id, user_id, chat_id, time()
            )
            if pending is None:
                return unavailable
            name, arguments = pending
            if arguments.pop(CALENDAR_CONNECTION_KEY, None) != getattr(calendar, "connection_id", None):
                return "Календарь изменился. Отправь запрос заново."
            if action == "cancel":
                result = "Изменение отменено."
                user_message = "Отменить изменение календаря"
            else:
                user_message = "Подтвердить изменение календаря"
                try:
                    async with asyncio.timeout(35):
                        proposal = CalendarProposal(name, arguments)
                        if isinstance(calendar, PersonalGoogleCalendar):
                            result = await self.assistant.execute(proposal, personal_calendar=calendar)
                        else:
                            result = await self.assistant.execute(proposal)
                except (MCPError, TimeoutError):
                    logger.warning("Не удалось подтвердить результат изменения календаря.")
                    result = "Результат не подтверждён. Проверьте календарь перед повтором."
            try:
                await asyncio.to_thread(
                    self.repository.append_exchange, user_id, chat_id, user_message, result, time()
                )
            except SQLiteError:
                logger.warning("Не удалось сохранить результат изменения календаря в историю.")
            return result

    # Кнопки в сообщениях планировщика и утренняя сводка ------------------------------

    async def snooze_alarm(self, user_id: int, chat_id: int, alarm_id: int) -> str:
        if user_id != chat_id or self.alarms is None:
            raise TelegramAccessDenied("Будильники доступны в личном чате с ботом.")
        fire_at = time() + SNOOZE_MINUTES * 60
        alarm = await asyncio.to_thread(self.alarms.snooze, user_id, alarm_id, fire_at)
        if alarm is None:
            return "Этот будильник уже отложен или удалён."
        return f"😴 Отложил «{alarm.text}»: напомню в {datetime.fromtimestamp(fire_at, TZ):%H:%M}."

    async def postpone_event(self, token: str, user_id: int, chat_id: int) -> dict[str, object]:
        """Кнопка «Перенести» из напоминания: показывает «Было / Станет» и ждёт подтверждения."""
        unavailable = {"result": "Кнопка больше недоступна. Попроси перенести событие сообщением."}
        if user_id != chat_id:
            return unavailable
        async with self.lock_for(user_id):
            calendar = await self.calendar_for(user_id)
            prepare = getattr(calendar, "prepare", None)
            if prepare is None:
                return unavailable
            pending = await asyncio.to_thread(self.repository.take_confirmation, token, user_id, chat_id, time())
            if pending is None or pending[0] != POSTPONE_NAME:
                return unavailable
            name, arguments = "reschedule_calendar_event", pending[1]
            connection_id = arguments.pop(CALENDAR_CONNECTION_KEY, None)
            if connection_id != getattr(calendar, "connection_id", None):
                return unavailable
            try:
                async with asyncio.timeout(20):
                    ok, text = await prepare(name, arguments)
            except (MCPError, TimeoutError):
                return {"result": "Календарь сейчас недоступен. Попробуй позже."}
            if not ok:
                return {"result": text}
            confirmation_id = self.confirmation_prefix + secrets.token_urlsafe(18)
            now = time()
            if connection_id is not None:
                arguments[CALENDAR_CONNECTION_KEY] = connection_id
            await asyncio.to_thread(
                self.repository.store_confirmation,
                confirmation_id, user_id, user_id, name, arguments, now + CONFIRMATION_TTL, now,
            )
        return {"result": text, "confirmation_id": confirmation_id}

    async def morning_digest(self, user_id: int, now: datetime | None = None) -> str:
        """Сводка на день из календарей, дел и почты. Собирается кодом, без вызова модели."""
        now = (now or datetime.now(TZ)).astimezone(TZ)
        today = f"{WEEKDAYS_SHORT[now.weekday()]} {now:%d.%m}"
        lines = [f"🌅 Доброе утро! Сегодня {today}."]
        calendar = await self.calendar_for(user_id)
        if hasattr(calendar, "get_events"):
            try:
                async with asyncio.timeout(15):
                    data = await calendar.get_events("today")
            except (MCPError, TimeoutError):
                lines += ["", "📅 Календарь сейчас недоступен."]
            else:
                events = data.get("events", [])
                lines += ["", "📅 События:" if events else "📅 Событий на сегодня нет."]
                for event in events:
                    when = event["when"].removeprefix(today).lstrip(", ")
                    lines.append(f"• {when} {event['calendar']} {event['title']}")
                lines += [f"⚠️ {error}" for error in data.get("errors", [])]
        page = await self.lists.list("todo", user_id)
        todo = [item.title for item in page.items if not item.done]
        lines += ["", "✅ Дела:" if todo else "✅ Невыполненных дел нет."]
        lines += [f"• {title}" for title in todo]
        if page.pages > 1:
            lines.append("• … остальные в /todo")
        personal_mail = await self.linked_gmail(user_id)
        if personal_mail is not None or self.has_mail_access(user_id):
            try:
                async with asyncio.timeout(15):
                    mail = await self.assistant.unread_overview(3, personal_mail=personal_mail)
            except (MCPError, TimeoutError):
                lines += ["", "✉️ Почта сейчас недоступна."]
            else:
                if mail is not None:
                    total = mail.get("unread_total") or 0
                    lines += ["", f"✉️ Непрочитанных писем: {total}" if total else "✉️ Непрочитанных писем нет."]
                    lines += [f"• {item['subject']} — {item['from']}" for item in mail.get("emails", [])[:3]]
        lines += ["", "Хорошего дня!"]
        return "\n".join(lines)

    async def digest(self, user_id: int, chat_id: int, enabled: bool | None = None) -> dict[str, object]:
        """Показать сводку сейчас или включить/выключить её отправку по утрам."""
        if user_id != chat_id or self.alarms is None:
            raise TelegramAccessDenied("Утренняя сводка доступна в личном чате с ботом.")
        if enabled is not None:
            await asyncio.to_thread(self.alarms.set_digest, user_id, chat_id, enabled)
            result = "Буду присылать сводку каждое утро в 8:00." if enabled else "Утренняя сводка выключена."
            return {"result": result, "digest_enabled": enabled}
        settings = await asyncio.to_thread(self.alarms.digest_settings)
        current = settings[user_id][1] if user_id in settings else user_id == self.owner_id
        async with self.lock_for(user_id):
            text = await self.morning_digest(user_id)
        return {"result": text, "digest_enabled": current}

    async def reset_context(self, user_id: int, chat_id: int) -> str:
        if user_id != chat_id:
            raise TelegramAccessDenied("Начать новый разговор можно в личном чате с ботом.")
        async with self.lock_for(user_id):
            await asyncio.to_thread(self.repository.reset_context, user_id, chat_id)
        return "Начали новый разговор. Что нужно сделать?"

    async def delete_data(self, user_id: int, chat_id: int) -> str:
        if user_id != chat_id:
            return "Удалить данные можно в личном чате с ботом."
        async with self.lock_for(user_id):
            await asyncio.to_thread(self.repository.delete_user, user_id)
        return "Твои настройки, сессии, история, списки и ожидающие подтверждения удалены."


def _history_messages(entries: list[dict], chars_per_message: int) -> list[ChatCompletionMessageParam]:
    return [
        {"role": "user" if entry["role"] == "user" else "assistant",
         "content": entry["content"][:chars_per_message]}
        for entry in entries
    ]


def _recent_history(entries: list[dict]) -> list[ChatCompletionMessageParam]:
    messages = _history_messages(entries, MAX_RECENT_MESSAGE_CHARS)
    start = len(messages)
    budget = RECENT_HISTORY_CHARS
    # Берём запрос и ответ вместе, начиная с последних обменов.
    while start >= 2:
        size = len(messages[start - 2]["content"]) + len(messages[start - 1]["content"])
        if size > budget:
            break
        budget -= size
        start -= 2
    return messages[start:]
