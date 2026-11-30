"""Последние события для админки."""

import logging
from collections import deque
from datetime import datetime

from ..assistant import TZ

BOT_EVENTS = {
    "Ошибка при подготовке или отправке ответа",
    "Ошибка при скачивании или распознавании голосового сообщения",
    "Процесс ядра завершился, останавливаем Telegram-бота",
    "Процесс Telegram-бота завершился с ошибкой",
}
LOG_LEVELS = {"INFO", "WARNING", "ERROR", "CRITICAL"}
POLLING_EVENTS = {
    "Run polling for bot ": "Начался опрос Telegram.",
    "Failed to fetch updates - ": "Не удалось получить обновления Telegram. Запрос будет повторён.",
    "Connection established (": "Соединение с Telegram восстановлено.",
}


class Journal(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self._entries: deque[str] = deque(maxlen=150)

    def emit(self, record: logging.LogRecord) -> None:
        self._append(record.levelname, "Ядро", record.getMessage())

    def bot_line(self, line: str) -> None:
        parts = line.strip().split(":", 2)
        if len(parts) != 3:
            return
        level, name, message = parts
        if level not in LOG_LEVELS:
            return
        if name == "harness.telegram" and message in BOT_EVENTS:
            self._append(level, "Бот", message)
        elif name == "aiogram.dispatcher":
            for prefix, event in POLLING_EVENTS.items():
                if message.startswith(prefix):
                    self._append(level, "Бот", event)
                    break

    def entries(self) -> list[str]:
        with self.lock:
            return list(self._entries)

    def _append(self, level: str, source: str, message: str) -> None:
        with self.lock:
            self._entries.append(f"{datetime.now(TZ):%d.%m %H:%M:%S}  {level}  {source}  {message}")
