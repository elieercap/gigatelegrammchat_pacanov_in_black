"""Обработчики и запуск дочернего процесса Telegram."""

import asyncio
import logging
import os
import re
from contextlib import aclosing, suppress
from importlib.metadata import PackageNotFoundError, version
from typing import Literal

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    BotCommand, BotCommandScopeAllGroupChats, BotCommandScopeAllPrivateChats,
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)
from aiogram.utils.token import TokenValidationError
import httpx

from .core_client import CalendarDecision, CoreClient, TodoOperation, TodoView

dp = Dispatcher()
logger = logging.getLogger("harness.telegram")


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


class TranscriptSetting(CallbackData, prefix="setting"):
    show: bool


class TodoAction(CallbackData, prefix="todo"):
    operation: Literal["list", "complete", "reopen", "delete"]
    item_id: int
    page: int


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


async def reply(m: Message, text: str, assistant: CoreClient) -> None:
    try:
        if m.chat.type == ChatType.PRIVATE and m.from_user is not None:
            result, confirmation_id = await assistant.answer_for_user(text, m.from_user.id, m.chat.id)
            keyboard = confirmation_keyboard(confirmation_id) if confirmation_id else None
            await m.answer(result, reply_markup=keyboard)
        else:
            await m.answer(await assistant.answer(text))
    except Exception:
        logger.exception("Ошибка при подготовке или отправке ответа")
        await m.answer("Не удалось отправить ответ. Попробуй ещё раз.")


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


def todo_keyboard(data: TodoView) -> InlineKeyboardMarkup | None:
    page, pages = data["page"], data["pages"]
    rows: list[list[InlineKeyboardButton]] = []
    for item in data["items"]:
        item_id, done = item["id"], item["done"]
        operation = "reopen" if done else "complete"
        label = "Вернуть" if done else "Готово"
        rows.append([
            InlineKeyboardButton(
                text=f"{label} #{item_id}",
                callback_data=TodoAction(operation=operation, item_id=item_id, page=page).pack(),
            ),
            InlineKeyboardButton(
                text=f"Удалить #{item_id}",
                callback_data=TodoAction(operation="delete", item_id=item_id, page=page).pack(),
            ),
        ])
    if pages > 1:
        controls = []
        if page > 1:
            controls.append(InlineKeyboardButton(
                text="←", callback_data=TodoAction(operation="list", item_id=0, page=page - 1).pack()
            ))
        controls.append(InlineKeyboardButton(text=f"{page}/{pages}", callback_data=TodoAction(
            operation="list", item_id=0, page=page
        ).pack()))
        if page < pages:
            controls.append(InlineKeyboardButton(
                text="→", callback_data=TodoAction(operation="list", item_id=0, page=page + 1).pack()
            ))
        rows.append(controls)
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def todo_text(data: TodoView) -> str:
    items = data["items"]
    page, pages = data["page"], data["pages"]
    lines = ["Список задач"]
    if not items:
        lines.append("Пока задач нет. Добавь задачу командой /todo add <название>.")
    else:
        lines.extend(
            f"{'✅' if item['done'] else '▫️'} #{item['id']} {item['title']}" for item in items
        )
    if pages > 1:
        lines.append(f"Страница {page} из {pages}")
    if data["result"]:
        lines.insert(0, data["result"])
    return "\n".join(lines)


async def show_todo(
    m: Message, assistant: CoreClient, *, operation: TodoOperation = "list", title: str | None = None
) -> None:
    if m.chat.type != ChatType.PRIVATE or m.from_user is None:
        await m.answer("Список задач доступен только в личном чате с ботом.")
        return
    try:
        data = await assistant.todo(operation, m.from_user.id, m.chat.id, title=title)
    except Exception:
        logger.exception("Не удалось выполнить операцию со списком задач")
        await m.answer("Не удалось обновить список задач. Попробуй ещё раз.")
        return
    await m.answer(todo_text(data), reply_markup=todo_keyboard(data))


@dp.message(Command("todo"))
async def cmd_todo(m: Message, command: CommandObject, assistant: CoreClient) -> None:
    args = (command.args or "").strip()
    if args.startswith("add") and (len(args) == 3 or args[3].isspace()):
        title = args[3:].strip()
        if not title:
            await m.answer("Укажи название в команде /todo add <название>.")
            return
        if len(title) > 240:
            await m.answer("Название задачи должно быть не длиннее 240 символов.")
            return
        await show_todo(m, assistant, operation="add", title=title)
        return
    if args and args != "list":
        await m.answer("Используй /todo для списка или /todo add <название> для новой задачи.")
        return
    await show_todo(m, assistant)


@dp.callback_query(TodoAction.filter())
async def on_todo_action(query: CallbackQuery, callback_data: TodoAction, assistant: CoreClient) -> None:
    message = query.message
    if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE:
        await query.answer("Список задач доступен в личном чате с ботом.", show_alert=True)
        return
    await query.answer()
    try:
        data = await assistant.todo(
            callback_data.operation, query.from_user.id, message.chat.id,
            page=callback_data.page, item_id=callback_data.item_id or None,
        )
    except Exception:
        logger.exception("Не удалось выполнить действие со списком задач")
        await message.answer("Не удалось обновить список задач. Попробуй ещё раз.")
        return
    with suppress(TelegramBadRequest):
        await message.edit_text(todo_text(data), reply_markup=todo_keyboard(data))


@dp.message(CommandStart())
async def cmd_start(m: Message) -> None:
    await m.answer("Привет! Я твой ассистент. Напиши сообщение или отправь голосовое. Список команд покажет /help.")


@dp.message(Command("help"))
async def cmd_help(m: Message) -> None:
    text = "Отправь текст или голосовое сообщение. Я отвечу текстом.\n\n"
    text += (
        "/start — начать разговор.\n/help — помощь.\n"
        "/version — версия бота.\n/myid — показать твой Telegram ID."
    )
    if m.chat.type == ChatType.PRIVATE:
        text += "\n/todo — список задач.\n/todo add <название> — добавить задачу."
        text += "\n/settings — личные настройки.\n/delete_data — удалить сохранённые ботом данные."
    await m.answer(text)


@dp.message(Command("version"))
async def cmd_version(m: Message) -> None:
    await m.answer(project_version_text())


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
    try:
        data = await m.bot.download(m.voice)
        if data is None:
            raise ValueError("Telegram не вернул файл голосового сообщения")
        with data:
            transcript = await assistant.transcribe(data.read())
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
        await m.answer(f"🎤 Распознал: {transcript}")
    await reply(m, transcript, assistant)


@dp.message(F.text)
async def on_text(m: Message, assistant: CoreClient) -> None:
    if m.text.startswith("/"):
        await cmd_help(m)
        return
    await reply(m, m.text, assistant)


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
                     BotCommand(command="help", description="Помощь"),
                     BotCommand(command="version", description="Версия бота"),
                     BotCommand(command="todo", description="Список задач"),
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
