"""Обработчики и запуск дочернего процесса Telegram."""

import asyncio
import logging
import os
from contextlib import aclosing, suppress

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.filters.callback_data import CallbackData
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.token import TokenValidationError

from .core_client import CalendarDecision, CoreClient

dp = Dispatcher()
logger = logging.getLogger("harness.telegram")


class CalendarConfirmation(CallbackData, prefix="cal"):
    action: CalendarDecision
    confirmation_id: str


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


@dp.message(CommandStart())
async def cmd_start(m: Message) -> None:
    await m.answer("Привет! Я твой ассистент. Напиши сообщение или отправь голосовое.")


@dp.message(Command("help"))
async def cmd_help(m: Message) -> None:
    await m.answer(
        "Отправь текст или голосовое сообщение. На голосовое я пришлю расшифровку и ответ.\n"
        "/delete_data — удалить сохранённые ботом данные."
    )


@dp.message(Command("delete_data"))
async def cmd_delete_data(m: Message, command: CommandObject, assistant: CoreClient) -> None:
    if m.chat.type != ChatType.PRIVATE or m.from_user is None:
        await m.answer("Удаление данных доступно в личном чате с ботом.")
        return
    if (command.args or "").strip() != "confirm":
        await m.answer(
            "Эта команда удалит всю сохранённую ботом историю чатов и сессий, "
            "твои списки и ожидающие подтверждения изменения. "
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
    await m.answer(f"🎤 Распознал: {transcript}")
    await reply(m, transcript, assistant)


@dp.message(F.text)
async def on_text(m: Message, assistant: CoreClient) -> None:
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
