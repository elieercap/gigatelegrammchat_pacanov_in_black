"""Обработчики и запуск дочернего процесса Telegram."""

import asyncio
import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager, suppress
from importlib.metadata import PackageNotFoundError, version
from typing import Literal, cast

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    BotCommand, BotCommandScopeAllGroupChats, BotCommandScopeAllPrivateChats,
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, MenuButtonDefault,
    MenuButtonWebApp, Message, ReplyKeyboardMarkup, WebAppInfo,
)
from aiogram.utils.token import TokenValidationError
import httpx

from .agent_protocol import (
    GOOGLE_INTEGRATIONS, MAX_IMAGE_SIZE, MAX_ITEM_TITLE, GoogleIntegration, ListKind, ListOperation, Stage,
)
from .core_client import AgentReply, CalendarDecision, CoreActionError, CoreClient, ListView, ShowProgress
from .mail_tools import DEFAULT_LIMIT, MAX_LIMIT

dp = Dispatcher()
logger = logging.getLogger("harness.telegram")
_STAGE_LABELS = {
    Stage.CONTEXT: "Читаю контекст разговора",
    Stage.OCR: "Распознаю текст на фото",
    Stage.TODO_READ: "Ищу в списке дел",
    Stage.TODO_WRITE: "Обновляю список дел",
    Stage.SHOPPING_READ: "Ищу в списке покупок",
    Stage.SHOPPING_WRITE: "Обновляю список покупок",
    Stage.CALENDAR: "Проверяю календарь",
    Stage.REPLY_OPTIONS: "Готовлю варианты ответа",
    Stage.MAIL: "Проверяю почту",
    Stage.ALARM: "Работаю с будильниками",
}
# Быстрые команды из ТЗ отправляют ассистенту готовый запрос.
_QUICK_REQUESTS = {
    "today": "Что у меня сегодня? Покажи события из подключённых календарей по времени и невыполненные дела.",
    "week": "Какие у меня события на ближайшую неделю в подключённых календарях?",
    "alarms": "Покажи мои активные будильники.",
    "reminders": "Включи напоминания за 30 минут до событий моих календарей.",
}
_LIST_LABELS = {"todo": "Список задач", "shopping": "Список покупок"}
_IMAGE_MIME_TYPES = {"image/jpeg", "image/png", "image/webp"}


def project_version_text() -> str:
    """Версия установленного пакета и короткий хеш коммита сборки."""
    try:
        installed_version = version("gigatelegrammchat-pacanov-in-black")
    except PackageNotFoundError:
        installed_version = "неизвестна"
    result = f"Версия бота {installed_version}"
    revision = os.getenv("GIGABOT_REVISION", "").strip()
    if re.fullmatch(r"[0-9a-fA-F]{7,40}", revision):
        result += f" ({revision[:7]})"
    return result


class CalendarConfirmation(CallbackData, prefix="cal"):
    action: CalendarDecision
    confirmation_id: str


class ReplyChoice(CallbackData, prefix="reply"):
    id: str
    option: int


class TranscriptSetting(CallbackData, prefix="setting"):
    show: bool


class TodoAction(CallbackData, prefix="todo"):
    operation: Literal["list", "complete", "reopen", "delete"]
    item_id: int
    page: int


class ShoppingAction(TodoAction, prefix="shopping"):
    pass


class MenuAction(CallbackData, prefix="menu"):
    action: Literal["home", "today", "week", "mail", "mail_more", "mail_important", "todo", "shopping", "alarms"]


# Кнопки в сообщениях, которые присылает планировщик ядра (см. agent_protocol).
class AlarmSnooze(CallbackData, prefix="snooze"):
    alarm_id: int


class EventPostpone(CallbackData, prefix="postpone"):
    token: str


class DigestToggle(CallbackData, prefix="digest"):
    enabled: bool


# Постоянные кнопки под полем ввода в личном чате.
KEYBOARD_ACTIONS = {"📅 Сегодня": "today", "✉️ Почта": "mail", "✅ Дела": "todo", "🛒 Покупки": "shopping"}


def main_keyboard() -> ReplyKeyboardMarkup:
    labels = [KeyboardButton(text=label) for label in KEYBOARD_ACTIONS]
    return ReplyKeyboardMarkup(
        keyboard=[labels[:2], labels[2:]], resize_keyboard=True, is_persistent=True,
        input_field_placeholder="Напиши, скажи голосом или нажми кнопку",
    )


def menu_button(label: str, action: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label, callback_data=MenuAction(action=action).pack())


# Адрес мини-приложения «Мой день» (HTTPS). Ядро передаёт его воркеру из настройки WEBAPP_URL.
WEBAPP_URL = os.environ.get("WEBAPP_URL", "")


def webapp_button() -> InlineKeyboardButton:
    return InlineKeyboardButton(text="📱 Открыть «Мой день»", web_app=WebAppInfo(url=WEBAPP_URL))


def home_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [menu_button("📅 Сегодня", "today"), menu_button("Неделя", "week")],
        [menu_button("✉️ Почта", "mail"), menu_button("⏰ Будильники", "alarms")],
        [menu_button("✅ Дела", "todo"), menu_button("🛒 Покупки", "shopping")],
    ]
    if WEBAPP_URL:
        rows.insert(0, [webapp_button()])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def digest_keyboard(enabled: bool) -> InlineKeyboardMarkup:
    toggle = "🔕 Не присылать по утрам" if enabled else "🔔 Присылать каждое утро в 8:00"
    rows = [[InlineKeyboardButton(text=toggle, callback_data=DigestToggle(enabled=not enabled).pack())]]
    if WEBAPP_URL:
        rows.insert(0, [webapp_button()])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def mail_keyboard(limit: int) -> InlineKeyboardMarkup:
    refresh = "mail" if limit == DEFAULT_LIMIT else "mail_more"
    controls = [menu_button("Обновить", refresh)]
    if limit == DEFAULT_LIMIT:
        controls.append(menu_button(f"Последние {MAX_LIMIT}", "mail_more"))
    return InlineKeyboardMarkup(inline_keyboard=[
        controls,
        [menu_button("Что важного?", "mail_important"), menu_button("В меню", "home")],
    ])


def confirmation_keyboard(confirmation_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="Подтвердить",
            callback_data=CalendarConfirmation(
                action="confirm", confirmation_id=confirmation_id
            ).pack(),
        ),
        InlineKeyboardButton(
            text="Отменить",
            callback_data=CalendarConfirmation(
                action="cancel", confirmation_id=confirmation_id
            ).pack(),
        ),
    ]])


def response_keyboard(response: AgentReply) -> InlineKeyboardMarkup | None:
    if response.confirmation_id is not None:
        return confirmation_keyboard(response.confirmation_id)
    if response.reply_options is None:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=label,
            callback_data=ReplyChoice(id=response.reply_options.id, option=option).pack(),
        )]
        for option, label in enumerate(response.reply_options.options)
    ])


@asynccontextmanager
async def temporary_progress(message: Message, initial: str) -> AsyncIterator[ShowProgress]:
    status: Message | None = None
    current = initial
    with suppress(TelegramAPIError, TimeoutError):
        async with asyncio.timeout(3):
            status = await message.answer(f"⏳ {initial}", disable_notification=True)

    async def update(stage: Stage) -> None:
        nonlocal current
        label = _STAGE_LABELS[stage]
        if status is None or label == current:
            return
        current = label
        with suppress(TelegramAPIError, TimeoutError):
            async with asyncio.timeout(2):
                await status.edit_text(f"⏳ {label}")

    try:
        yield update
    finally:
        if status is not None:
            with suppress(TelegramAPIError, TimeoutError):
                async with asyncio.timeout(4):
                    try:
                        await status.delete()
                    except TelegramRetryAfter as exc:
                        if exc.retry_after <= 2:
                            await asyncio.sleep(exc.retry_after)
                            await status.delete()


async def send_answer(
    m: Message, text: str, *, keyboard: InlineKeyboardMarkup | None = None
) -> None:
    # Telegram считает UTF-16, поэтому 2 000 кодовых точек укладываются и с эмодзи.
    size = 2_000
    for start in range(0, len(text), size):
        await m.answer(
            text[start:start + size], reply_markup=keyboard if start + size >= len(text) else None
        )


async def reply(
    m: Message, text: str, assistant: CoreClient, progress: ShowProgress, *, user_id: int | None = None,
) -> None:
    try:
        if user_id is None and m.from_user is not None and not m.from_user.is_bot:
            user_id = m.from_user.id
        if m.chat.type == ChatType.PRIVATE and user_id is not None:
            response = await assistant.answer_for_user(
                text, user_id, m.chat.id, progress=progress
            )
            await send_answer(m, response.text, keyboard=response_keyboard(response))
        else:
            await send_answer(m, await assistant.answer(text, user_id, m.chat.id))
    except CoreActionError as exc:
        await m.answer(str(exc))
    except Exception:
        logger.exception("Ошибка при подготовке или отправке ответа")
        await m.answer("Не удалось отправить ответ. Попробуй ещё раз.")


@dp.callback_query(ReplyChoice.filter())
async def on_reply_choice(query: CallbackQuery, callback_data: ReplyChoice, assistant: CoreClient) -> None:
    message = query.message
    if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
        await query.answer("Эти кнопки доступны в личном чате с ботом.", show_alert=True)
        return
    with suppress(TelegramBadRequest):
        await query.answer()
    async with temporary_progress(message, "Обрабатываю выбор") as progress:
        try:
            response = await assistant.choose_reply(
                callback_data.id, callback_data.option, query.from_user.id, message.chat.id,
                progress=progress,
            )
        except CoreActionError as exc:
            await message.answer(str(exc))
            return
        except Exception:
            logger.exception("Не удалось обработать вариант ответа")
            await message.answer("Не удалось обработать выбор. Попробуй ответить сообщением.")
            return
        with suppress(TelegramAPIError):
            await message.edit_reply_markup(reply_markup=None)
        await send_answer(message, response.text, keyboard=response_keyboard(response))


@dp.callback_query(CalendarConfirmation.filter())
async def on_calendar_confirmation(
    query: CallbackQuery, callback_data: CalendarConfirmation, assistant: CoreClient
) -> None:
    message = query.message
    if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
        await query.answer("Это действие доступно в личном чате с ботом.", show_alert=True)
        return
    with suppress(TelegramBadRequest):
        await query.answer()
    try:
        result = await assistant.resolve_confirmation(
            callback_data.action, callback_data.confirmation_id, query.from_user.id, message.chat.id
        )
    except Exception:
        logger.exception("Не удалось получить результат операции с календарём")
        await message.answer("Не удалось получить результат. Проверь календарь перед повтором.")
        return
    with suppress(TelegramBadRequest):
        await message.edit_reply_markup(reply_markup=None)
    await message.answer(result)


def _private_message(query: CallbackQuery) -> Message | None:
    message = query.message
    if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
        return None
    return message


@dp.callback_query(AlarmSnooze.filter())
async def on_alarm_snooze(query: CallbackQuery, callback_data: AlarmSnooze, assistant: CoreClient) -> None:
    message = _private_message(query)
    if message is None:
        await query.answer("Будильники доступны в личном чате с ботом.", show_alert=True)
        return
    try:
        result = await assistant.snooze_alarm(callback_data.alarm_id, query.from_user.id, message.chat.id)
    except Exception:
        logger.exception("Не удалось отложить будильник")
        await query.answer("Не удалось отложить будильник. Попробуй ещё раз.", show_alert=True)
        return
    with suppress(TelegramBadRequest):
        await query.answer()
    with suppress(TelegramBadRequest):
        await message.edit_reply_markup(reply_markup=None)
    await message.answer(result)


@dp.callback_query(EventPostpone.filter())
async def on_event_postpone(query: CallbackQuery, callback_data: EventPostpone, assistant: CoreClient) -> None:
    message = _private_message(query)
    if message is None:
        await query.answer("Это действие доступно в личном чате с ботом.", show_alert=True)
        return
    with suppress(TelegramBadRequest):
        await query.answer()
    try:
        response = await assistant.postpone_event(callback_data.token, query.from_user.id, message.chat.id)
    except Exception:
        logger.exception("Не удалось подготовить перенос события")
        await message.answer("Не удалось подготовить перенос. Попроси перенести событие сообщением.")
        return
    await send_answer(message, response.text, keyboard=response_keyboard(response))


@dp.callback_query(DigestToggle.filter())
async def on_digest_toggle(query: CallbackQuery, callback_data: DigestToggle, assistant: CoreClient) -> None:
    message = _private_message(query)
    if message is None:
        await query.answer("Сводка доступна в личном чате с ботом.", show_alert=True)
        return
    try:
        result, enabled = await assistant.digest(query.from_user.id, message.chat.id, callback_data.enabled)
    except Exception:
        logger.exception("Не удалось изменить настройку утренней сводки")
        await query.answer("Не удалось сохранить настройку. Попробуй ещё раз.", show_alert=True)
        return
    with suppress(TelegramBadRequest):
        await query.answer(result)
    with suppress(TelegramBadRequest):
        await message.edit_reply_markup(reply_markup=digest_keyboard(enabled))


def settings_keyboard(show_transcript: bool, is_admin: bool) -> InlineKeyboardMarkup:
    toggle = not show_transcript
    label = "Выключить расшифровку" if show_transcript else "Включить расшифровку"
    rows = [[InlineKeyboardButton(
        text=label, callback_data=TranscriptSetting(show=toggle).pack()
    )]]
    if is_admin:
        rows.append([InlineKeyboardButton(text="Администрирование", callback_data="settings:admin")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(TranscriptSetting.filter())
async def on_transcript_setting(
    query: CallbackQuery, callback_data: TranscriptSetting, assistant: CoreClient
) -> None:
    message = query.message
    if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
        await query.answer("Настройки доступны в личном чате с ботом.", show_alert=True)
        return
    await query.answer()
    try:
        result, show_transcript, is_admin = await assistant.set_settings(
            query.from_user.id, message.chat.id, callback_data.show
        )
    except Exception:
        logger.exception("Не удалось обновить настройки пользователя")
        await message.answer("Не удалось сохранить настройку. Попробуй ещё раз.")
        return
    text = (
        f"{result}\n\nРасшифровка голосовых: {'включена' if show_transcript else 'выключена'}.\n"
        f"Статус доступа: {'администратор' if is_admin else 'пользователь'}."
    )
    with suppress(TelegramBadRequest):
        await message.edit_text(text, reply_markup=settings_keyboard(show_transcript, is_admin))


@dp.callback_query(F.data == "settings:admin")
async def on_settings_admin(query: CallbackQuery, assistant: CoreClient) -> None:
    message = query.message
    if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
        await query.answer("Администрирование доступно в личном чате с ботом.", show_alert=True)
        return
    await query.answer()
    await show_admin_status(message, query.from_user.id, assistant)


async def show_admin_status(m: Message, user_id: int, assistant: CoreClient) -> None:
    try:
        result = await assistant.admin_status(user_id, m.chat.id)
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 403:
            await m.answer("Эта команда доступна администратору бота.")
            return
        logger.exception("Не удалось проверить статус администратора")
        await m.answer("Не удалось проверить доступ. Попробуй ещё раз.")
        return
    except Exception:
        logger.exception("Не удалось проверить статус администратора")
        await m.answer("Не удалось проверить доступ. Попробуй ещё раз.")
        return
    await m.answer(result)


def list_keyboard(kind: ListKind, data: ListView) -> InlineKeyboardMarkup | None:
    callback_type = ShoppingAction if kind == "shopping" else TodoAction
    page, pages = data["page"], data["pages"]
    rows: list[list[InlineKeyboardButton]] = []
    for item in data["items"]:
        item_id, done = item["id"], item["done"]
        operation = "reopen" if done else "complete"
        label = "Вернуть" if done else ("Куплено" if kind == "shopping" else "Готово")
        rows.append([
            InlineKeyboardButton(
                text=f"{label} #{item_id}",
                callback_data=callback_type(operation=operation, item_id=item_id, page=page).pack(),
            ),
            InlineKeyboardButton(
                text=f"Удалить #{item_id}",
                callback_data=callback_type(operation="delete", item_id=item_id, page=page).pack(),
            ),
        ])
    if pages > 1:
        controls = []
        if page > 1:
            controls.append(InlineKeyboardButton(
                text="←", callback_data=callback_type(operation="list", item_id=0, page=page - 1).pack()
            ))
        controls.append(InlineKeyboardButton(text=f"{page}/{pages}", callback_data=callback_type(
            operation="list", item_id=0, page=page
        ).pack()))
        if page < pages:
            controls.append(InlineKeyboardButton(
                text="→", callback_data=callback_type(operation="list", item_id=0, page=page + 1).pack()
            ))
        rows.append(controls)
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def list_text(kind: ListKind, data: ListView) -> str:
    items = data["items"]
    page, pages = data["page"], data["pages"]
    lines = [_LIST_LABELS[kind]]
    if not items:
        lines.append(f"Пока здесь пусто. Добавь позицию командой /{kind} add <название>.")
    else:
        lines.extend(
            f"{'✅' if item['done'] else '▫️'} #{item['id']} {item['title']}" for item in items
        )
    if pages > 1:
        lines.append(f"Страница {page} из {pages}")
    if data["result"]:
        lines.insert(0, data["result"])
    return "\n".join(lines)


async def show_list(
    m: Message, assistant: CoreClient, kind: ListKind, *,
    operation: ListOperation = "list", title: str | None = None, user_id: int | None = None,
) -> None:
    if user_id is None and m.from_user is not None:
        user_id = m.from_user.id
    if m.chat.type != ChatType.PRIVATE or user_id is None:
        await m.answer(f"{_LIST_LABELS[kind]} доступен в личном чате с ботом.")
        return
    try:
        data = await assistant.personal_list(kind, operation, user_id, m.chat.id, title=title)
    except Exception:
        logger.exception("Не удалось выполнить операцию с личным списком")
        await m.answer("Не удалось обновить список. Попробуй ещё раз.")
        return
    await m.answer(list_text(kind, data), reply_markup=list_keyboard(kind, data))


@dp.message(Command("todo", "shopping", "shop"))
async def cmd_list(m: Message, command: CommandObject, assistant: CoreClient) -> None:
    kind: ListKind = "todo" if command.command == "todo" else "shopping"
    args = (command.args or "").strip()
    if args.startswith("add") and (len(args) == 3 or args[3].isspace()):
        title = args[3:].strip()
        if not title:
            await m.answer(f"Укажи название в команде /{kind} add <название>.")
            return
        if len(title) > MAX_ITEM_TITLE:
            await m.answer(f"Название должно быть не длиннее {MAX_ITEM_TITLE} символов.")
            return
        await show_list(m, assistant, kind, operation="add", title=title)
        return
    if args and args != "list":
        await m.answer(f"Используй /{kind} для списка или /{kind} add <название> для новой позиции.")
        return
    await show_list(m, assistant, kind)


@dp.message(Command(*_QUICK_REQUESTS))
async def cmd_quick_request(m: Message, command: CommandObject, assistant: CoreClient) -> None:
    if m.chat.type != ChatType.PRIVATE or m.from_user is None:
        await m.answer("Эта команда доступна в личном чате с ботом.")
        return
    async with temporary_progress(m, "Обрабатываю запрос") as progress:
        await reply(m, _QUICK_REQUESTS[command.command], assistant, progress)


async def show_mail(
    m: Message, assistant: CoreClient, user_id: int, limit: int = DEFAULT_LIMIT, *, important: bool = False,
) -> None:
    async with temporary_progress(m, "Ищу важные письма" if important else "Проверяю почту"):
        try:
            text = await assistant.unread_mail(user_id, m.chat.id, limit, important=important)
        except CoreActionError as exc:
            text = str(exc)
        except Exception:
            logger.exception("Не удалось получить сообщения почты")
            text = "Не удалось проверить почту. Попробуй ещё раз."
    await send_answer(m, text, keyboard=mail_keyboard(limit))


@dp.message(Command("digest"))
async def cmd_digest(m: Message, assistant: CoreClient) -> None:
    if m.chat.type != ChatType.PRIVATE or m.from_user is None:
        await m.answer("Сводка доступна в личном чате с ботом.")
        return
    async with temporary_progress(m, "Собираю сводку на день"):
        try:
            text, enabled = await assistant.digest(m.from_user.id, m.chat.id)
        except Exception:
            logger.exception("Не удалось собрать сводку на день")
            await m.answer("Не удалось собрать сводку. Попробуй ещё раз.")
            return
    await send_answer(m, text, keyboard=digest_keyboard(enabled))


@dp.message(Command("mail"))
async def cmd_mail(m: Message, assistant: CoreClient) -> None:
    if m.chat.type != ChatType.PRIVATE or m.from_user is None:
        await m.answer("Почта доступна в личном чате с ботом.")
        return
    await show_mail(m, assistant, m.from_user.id)


@dp.message(Command(*GOOGLE_INTEGRATIONS))
async def cmd_google_integration(m: Message, assistant: CoreClient, bot: Bot, command: CommandObject) -> None:
    if m.chat.type != ChatType.PRIVATE or m.from_user is None:
        await m.answer("Подключение Google доступно в личном чате с ботом.")
        return
    integration = cast(GoogleIntegration, command.command)
    name = GOOGLE_INTEGRATIONS[integration]
    try:
        username = (await bot.me()).username
        if not username:
            await m.answer("Не удалось определить имя бота. Попробуй позже.")
            return
        text, url = await assistant.begin_google(m.from_user.id, m.chat.id, integration, username)
    except Exception:
        logger.exception("Не удалось начать подключение Google")
        await m.answer("Не удалось открыть подключение Google. Попробуй позже.")
        return
    keyboard = None
    if url:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"Подключить {name}", url=url)]])
    await m.answer(text, reply_markup=keyboard)


@dp.callback_query(MenuAction.filter())
async def on_menu_action(query: CallbackQuery, callback_data: MenuAction, assistant: CoreClient) -> None:
    m = query.message
    user_id = query.from_user.id
    if not isinstance(m, Message) or m.chat.type != ChatType.PRIVATE or m.chat.id != user_id:
        await query.answer("Открой меню в личном чате с ботом.", show_alert=True)
        return
    await query.answer()
    action = callback_data.action
    if action == "home":
        await m.answer("Что открыть?", reply_markup=home_keyboard())
    elif action in ("todo", "shopping"):
        await show_list(m, assistant, action, user_id=user_id)
    elif action in ("mail", "mail_more"):
        await show_mail(m, assistant, user_id, MAX_LIMIT if action == "mail_more" else DEFAULT_LIMIT)
    elif action == "mail_important":
        await show_mail(m, assistant, user_id, MAX_LIMIT, important=True)
    else:
        async with temporary_progress(m, "Обрабатываю запрос") as progress:
            await reply(m, _QUICK_REQUESTS[action], assistant, progress, user_id=user_id)


@dp.callback_query(TodoAction.filter())
@dp.callback_query(ShoppingAction.filter())
async def on_list_action(query: CallbackQuery, callback_data: TodoAction, assistant: CoreClient) -> None:
    kind: ListKind = "shopping" if isinstance(callback_data, ShoppingAction) else "todo"
    message = query.message
    if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
        await query.answer(f"{_LIST_LABELS[kind]} доступен в личном чате с ботом.", show_alert=True)
        return
    await query.answer()
    try:
        data = await assistant.personal_list(
            kind, callback_data.operation, query.from_user.id, message.chat.id,
            page=callback_data.page, item_id=callback_data.item_id or None,
        )
    except Exception:
        logger.exception("Не удалось выполнить действие с личным списком")
        await message.answer("Не удалось обновить список. Попробуй ещё раз.")
        return
    with suppress(TelegramBadRequest):
        await message.edit_text(list_text(kind, data), reply_markup=list_keyboard(kind, data))


@dp.message(CommandStart())
async def cmd_start(m: Message, assistant: CoreClient, command: CommandObject) -> None:
    service, separator, receipt = (command.args or "").partition("_")
    if separator and service in GOOGLE_INTEGRATIONS:
        if m.chat.type != ChatType.PRIVATE or m.from_user is None:
            await m.answer("Подключение Google доступно в личном чате с ботом.")
            return
        integration = cast(GoogleIntegration, service)
        try:
            text = await assistant.confirm_google(m.from_user.id, m.chat.id, integration, receipt)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 422:
                text = f"Ссылка подтверждения недействительна. Отправь /{integration}, чтобы начать заново."
            else:
                text = "Не удалось подтвердить подключение. Попробуй ещё раз."
        except httpx.RequestError:
            text = "Не удалось подтвердить подключение. Попробуй ещё раз."
        await m.answer(text)
        return
    if m.from_user is not None and not m.from_user.is_bot:
        try:
            await assistant.register(m.from_user.id, m.chat.id)
        except Exception as exc:
            logger.warning("Не удалось учесть запуск бота: %s", type(exc).__name__)
    greeting = "Привет! Напиши сообщение, отправь голосовое или фото с текстом. Список команд покажет /help."
    if m.chat.type != ChatType.PRIVATE:
        await m.answer(greeting)
        return
    # Постоянные кнопки под полем ввода и быстрые действия в отдельном сообщении.
    await m.answer(greeting, reply_markup=main_keyboard())
    await m.answer("Что открыть?", reply_markup=home_keyboard())


@dp.message(Command("app"))
async def cmd_app(m: Message) -> None:
    if m.chat.type != ChatType.PRIVATE:
        await m.answer("Мини-приложение открывается в личном чате с ботом.")
        return
    if not WEBAPP_URL:
        await m.answer("Мини-приложение пока не подключено.")
        return
    await m.answer(
        "События, дела, покупки и будильники на одном экране.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[webapp_button()]]),
    )


@dp.message(Command("menu"))
async def cmd_menu(m: Message) -> None:
    if m.chat.type != ChatType.PRIVATE:
        await m.answer("Меню доступно в личном чате с ботом.")
        return
    await m.answer("Что открыть?", reply_markup=home_keyboard())


@dp.message(Command("help"))
async def cmd_help(m: Message) -> None:
    text = "Можно написать, отправить голосовое или прислать фото с текстом.\n\n"
    text += (
        "/start — начать разговор.\n/help — помощь.\n"
        "/version — версия бота.\n/myid — показать твой Telegram ID."
    )
    if m.chat.type == ChatType.PRIVATE:
        text += "\n/menu — открыть кнопки быстрых действий."
        text += "\n/today — события и дела на сегодня.\n/week — события на неделю."
        text += "\n/calendar — подключить личный Google Календарь."
        text += "\n/gmail — подключить личный Gmail.\n/mail — непрочитанные письма."
        text += "\n/alarms — мои будильники. Поставить: «Поставь будильник на 7:00» или «через 5 минут»."
        text += "\n/reminders — напоминания за 30 минут до событий календаря."
        text += "\n/digest — сводка на день; её можно получать каждое утро в 8:00."
        text += "\n/todo — список задач.\n/todo add <название> — добавить задачу."
        text += "\n/shopping — покупки.\n/shopping add <название> — добавить покупку."
        text += "\nК фото можно добавить подпись, например «Добавь это в список покупок»."
        text += "\n/new — очистить контекст и начать новый разговор."
        text += "\n/settings — личные настройки.\n/delete_data — удалить сохранённые ботом данные."
    await m.answer(text)


@dp.message(Command("version"))
async def cmd_version(m: Message) -> None:
    await m.answer(project_version_text())


@dp.message(Command("new"))
async def cmd_new(m: Message, assistant: CoreClient) -> None:
    if m.chat.type != ChatType.PRIVATE or m.from_user is None:
        await m.answer("Начать новый разговор можно в личном чате с ботом.")
        return
    try:
        result = await assistant.reset_context(m.from_user.id, m.chat.id)
    except Exception:
        logger.exception("Не удалось очистить контекст разговора")
        await m.answer("Не удалось начать новый разговор. Попробуй ещё раз.")
        return
    await m.answer(result)


@dp.message(Command("settings"))
async def cmd_settings(m: Message, assistant: CoreClient) -> None:
    if m.chat.type != ChatType.PRIVATE or m.from_user is None:
        await m.answer("Настройки доступны в личном чате с ботом.")
        return
    try:
        result, show_transcript, is_admin = await assistant.settings(m.from_user.id, m.chat.id)
    except Exception:
        logger.exception("Не удалось получить настройки пользователя")
        await m.answer("Не удалось загрузить настройки. Попробуй ещё раз.")
        return
    text = (
        f"{result}\n\nРасшифровка голосовых: {'включена' if show_transcript else 'выключена'}.\n"
        f"Статус доступа: {'администратор' if is_admin else 'пользователь'}."
    )
    await m.answer(text, reply_markup=settings_keyboard(show_transcript, is_admin))


@dp.message(Command("myid"))
async def cmd_myid(m: Message) -> None:
    if m.from_user is None:
        await m.answer("Не удалось определить Telegram ID отправителя.")
        return
    await m.answer(f"Твой Telegram ID: {m.from_user.id}")


@dp.message(Command("admin"))
async def cmd_admin(m: Message, assistant: CoreClient) -> None:
    if m.chat.type != ChatType.PRIVATE or m.from_user is None:
        await m.answer("Администрирование доступно только в личном чате с ботом.")
        return
    await show_admin_status(m, m.from_user.id, assistant)


@dp.message(Command("delete_data"))
async def cmd_delete_data(m: Message, command: CommandObject, assistant: CoreClient) -> None:
    if m.chat.type != ChatType.PRIVATE or m.from_user is None:
        await m.answer("Удаление данных доступно в личном чате с ботом.")
        return
    if (command.args or "").strip() != "confirm":
        await m.answer(
            "Эта команда удалит всю сохранённую ботом историю чатов и сессий, "
            "твои списки и ожидающие подтверждения изменения. "
            "Твои настройки бота будут удалены вместе с остальными данными. "
            "Для удаления отправь /delete_data confirm."
        )
        return

    try:
        result = await assistant.delete_data(m.from_user.id, m.chat.id)
    except Exception:
        logger.exception("Не удалось удалить данные пользователя")
        await m.answer("Не удалось удалить данные. Попробуй ещё раз.")
        return
    await m.answer(result)


@dp.message(F.voice)
async def on_voice(m: Message, assistant: CoreClient) -> None:
    async with temporary_progress(m, "Распознаю голосовое сообщение") as progress:
        try:
            data = await m.bot.download(m.voice)
            if data is None:
                raise ValueError("Telegram не вернул файл голосового сообщения")
            with data:
                user_id = m.from_user.id if m.from_user is not None and not m.from_user.is_bot else None
                transcript = await assistant.transcribe(data.read(), user_id)
        except CoreActionError as exc:
            await m.answer(str(exc))
            return
        except Exception:
            logger.exception("Ошибка при скачивании или распознавании голосового сообщения")
            await m.answer("Не удалось распознать голосовое сообщение. Попробуй ещё раз.")
            return
        if not transcript:
            await m.answer("В голосовом сообщении не удалось разобрать речь.")
            return
        show_transcript = m.chat.type != ChatType.PRIVATE
        if m.chat.type == ChatType.PRIVATE and m.from_user is not None:
            try:
                _, show_transcript, _ = await assistant.settings(m.from_user.id, m.chat.id)
            except Exception:
                logger.exception("Не удалось получить настройку расшифровки")
        if show_transcript:
            await send_answer(m, f"🎤 Распознал: {transcript}")
        await reply(m, transcript, assistant, progress)


@dp.message(F.photo | F.document.mime_type.in_(_IMAGE_MIME_TYPES))
async def on_photo(m: Message, assistant: CoreClient) -> None:
    if m.chat.type != ChatType.PRIVATE or m.from_user is None:
        return
    photo = m.photo[-1] if m.photo else m.document
    if photo.file_size is not None and photo.file_size > MAX_IMAGE_SIZE:
        await m.answer("Фото должно быть не больше 8 МБ.")
        return
    async with temporary_progress(m, "Загружаю фото") as progress:
        try:
            data = await m.bot.download(photo)
            if data is None:
                raise ValueError("Telegram не вернул файл изображения")
            with data:
                image = data.read(MAX_IMAGE_SIZE + 1)
            if len(image) > MAX_IMAGE_SIZE:
                await m.answer("Фото должно быть не больше 8 МБ.")
                return
            response = await assistant.answer_photo(
                image, m.caption or "", m.from_user.id, m.chat.id, progress=progress
            )
            await send_answer(m, response.text, keyboard=response_keyboard(response))
        except CoreActionError as exc:
            await m.answer(str(exc))
        except Exception:
            logger.exception("Ошибка при скачивании или распознавании фотографии")
            await m.answer("Не удалось обработать фото. Попробуй ещё раз.")


@dp.message(F.chat.type == ChatType.PRIVATE, F.text.in_(KEYBOARD_ACTIONS))
async def on_keyboard_button(m: Message, assistant: CoreClient) -> None:
    if m.from_user is None:
        return
    action, user_id = KEYBOARD_ACTIONS[m.text], m.from_user.id
    if action in ("todo", "shopping"):
        await show_list(m, assistant, action, user_id=user_id)
    elif action == "mail":
        await show_mail(m, assistant, user_id)
    else:
        async with temporary_progress(m, "Обрабатываю запрос") as progress:
            await reply(m, _QUICK_REQUESTS[action], assistant, progress, user_id=user_id)


@dp.message(F.text)
async def on_text(m: Message, assistant: CoreClient) -> None:
    if m.text.startswith("/"):
        await cmd_help(m)
        return
    async with temporary_progress(m, "Обрабатываю запрос") as progress:
        await reply(m, m.text, assistant, progress)


def worker_setting(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"Ядро не передало {name}. Запустите приложение через основную команду.")
    return value


async def watch_parent(parent_pid: int) -> None:
    while True:
        await asyncio.sleep(1)
        if os.getppid() != parent_pid:
            logger.info("Процесс ядра завершился, останавливаем Telegram-бота")
            await dp.stop_polling()
            return


async def run_bot() -> None:
    try:
        core_url = worker_setting("BOT_CORE_URL")
        core_token = worker_setting("BOT_CORE_TOKEN")
        parent_pid = int(worker_setting("BOT_CORE_PARENT_PID"))
        bot = Bot(worker_setting("BOT_TOKEN"))
    except (ValueError, TokenValidationError) as error:
        raise SystemExit(str(error)) from None
    if os.name == "posix" and os.getppid() != parent_pid:
        return
    async with aclosing(CoreClient(core_url, core_token)) as assistant:
        watcher = asyncio.create_task(watch_parent(parent_pid)) if os.name == "posix" else None
        try:
            try:
                await bot.set_my_commands(
                    [BotCommand(command="start", description="Начать"),
                     *([BotCommand(command="app", description="Мой день — мини-приложение")] if WEBAPP_URL else []),
                     BotCommand(command="menu", description="Открыть меню"),
                     BotCommand(command="help", description="Помощь"),
                     BotCommand(command="today", description="План на сегодня"),
                     BotCommand(command="week", description="События на неделю"),
                     BotCommand(command="calendar", description="Подключить Google Календарь"),
                     BotCommand(command="gmail", description="Подключить Gmail"),
                     BotCommand(command="mail", description="Непрочитанные письма"),
                     BotCommand(command="alarms", description="Мои будильники"),
                     BotCommand(command="reminders", description="Напоминания о событиях"),
                     BotCommand(command="digest", description="Сводка на день"),
                     BotCommand(command="version", description="Версия бота"),
                     BotCommand(command="todo", description="Список задач"),
                     BotCommand(command="shopping", description="Список покупок"),
                     BotCommand(command="new", description="Начать новый разговор"),
                     BotCommand(command="settings", description="Настройки"),
                     BotCommand(command="myid", description="Мой Telegram ID"),
                     BotCommand(command="delete_data", description="Удалить мои данные")],
                    scope=BotCommandScopeAllPrivateChats(),
                )
                await bot.set_my_commands(
                    [BotCommand(command="start", description="Начать"),
                     BotCommand(command="help", description="Помощь"),
                     BotCommand(command="version", description="Версия бота"),
                     BotCommand(command="myid", description="Мой Telegram ID")],
                    scope=BotCommandScopeAllGroupChats(),
                )
            except TelegramAPIError:
                logger.warning("Не удалось зарегистрировать меню Telegram-команд, продолжаем запуск")
            try:
                await bot.set_chat_menu_button(menu_button=(
                    MenuButtonWebApp(text="Мой день", web_app=WebAppInfo(url=WEBAPP_URL))
                    if WEBAPP_URL else MenuButtonDefault()
                ))
            except TelegramAPIError:
                logger.warning("Не удалось настроить кнопку мини-приложения, продолжаем запуск")
            await dp.start_polling(bot, assistant=assistant, tasks_shutdown_timeout=3)
        except Exception:
            logger.exception("Процесс Telegram-бота завершился с ошибкой")
            raise
        finally:
            if watcher is not None:
                watcher.cancel()
                with suppress(asyncio.CancelledError):
                    await watcher


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_bot())


if __name__ == "__main__":
    main()
