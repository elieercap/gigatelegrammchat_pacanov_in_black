"""Прикладные операции со списком дел."""

import asyncio
import json
from dataclasses import asdict, dataclass
from typing import Literal

from .repository import SQLiteRepository, TodoItem

TODO_PAGE_SIZE = 7
MAX_TODO_PAGE = 1_000_000_000
MAX_TODO_TITLE = 240
MAX_TODO_ID = 2**63 - 1
TodoOperation = Literal["list", "add", "complete", "reopen", "delete"]


class TodoInputError(ValueError):
    """Некорректный параметр задачи."""


@dataclass(frozen=True)
class TodoPage:
    items: list[TodoItem]
    page: int
    pages: int


@dataclass(frozen=True)
class TodoChange:
    message: str
    ok: bool
    item_id: int | None = None


class TodoService:
    def __init__(self, repository: SQLiteRepository) -> None:
        self.repository = repository

    async def list(self, user_id: int, page: int = 1) -> TodoPage:
        items, count = await asyncio.to_thread(
            self.repository.list_todos, user_id, TODO_PAGE_SIZE, (page - 1) * TODO_PAGE_SIZE
        )
        pages = max(1, (count + TODO_PAGE_SIZE - 1) // TODO_PAGE_SIZE)
        if page > pages:
            return await self.list(user_id, pages)
        return TodoPage(items, page, pages)

    async def change(
        self, user_id: int, operation: TodoOperation, *, title: str = "", item_id: int = 0
    ) -> TodoChange:
        if operation == "add":
            title = " ".join(title.split())
            if not title or len(title) > MAX_TODO_TITLE:
                raise TodoInputError(f"В названии задачи должно быть от 1 до {MAX_TODO_TITLE} символов.")
            item = await asyncio.to_thread(self.repository.add_todo, user_id, title)
            return TodoChange("Задача добавлена.", True, item.id)
        if operation in ("complete", "reopen"):
            done = operation == "complete"
            found = await asyncio.to_thread(self.repository.set_todo_done, user_id, item_id, done)
            message = "Задача выполнена." if done else "Задача снова в работе."
        elif operation == "delete":
            found = await asyncio.to_thread(self.repository.delete_todo, user_id, item_id)
            message = "Задача удалена."
        else:
            raise TodoInputError("Выбери действие со списком дел.")
        if found:
            return TodoChange(message, True, item_id)
        return TodoChange("Задача не найдена.", False)


_TODO_TOOLS: dict[str, tuple[TodoOperation, str]] = {
    "get_todo_list": ("list", "Показать список дел пользователя по страницам."),
    "add_to_todo_list": ("add", "Добавить одну задачу с указанным названием."),
    "complete_todo_item": ("complete", "Отметить указанную задачу выполненной."),
    "reopen_todo_item": ("reopen", "Вернуть указанную задачу в работу."),
    "delete_todo_item": ("delete", "Удалить указанную задачу по явной просьбе пользователя."),
}


class UserTodoTools:
    """Инструменты модели, привязанные к подтверждённому Telegram-пользователю."""

    def __init__(self, service: TodoService, user_id: int) -> None:
        self._service = service
        self._user_id = user_id

    @property
    def descriptors(self) -> list[dict]:
        tools = []
        for name, (operation, description) in _TODO_TOOLS.items():
            if operation == "list":
                properties = {"page": {"type": "integer", "minimum": 1, "maximum": MAX_TODO_PAGE}}
                required = []
            elif operation == "add":
                properties = {"title": {"type": "string", "minLength": 1, "maxLength": MAX_TODO_TITLE}}
                required = ["title"]
            else:
                properties = {"item_id": {"type": "integer", "minimum": 1, "maximum": MAX_TODO_ID}}
                required = ["item_id"]
            tools.append({
                "name": name,
                "description": description,
                "inputSchema": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                    "additionalProperties": False,
                },
            })
        return tools

    async def call(self, name: str, arguments: dict) -> tuple[str, str | None]:
        operation, _ = _TODO_TOOLS[name]
        if operation == "list":
            page = await self._service.list(self._user_id, int(arguments.get("page", 1)))
            return json.dumps(asdict(page), ensure_ascii=False), None
        try:
            if operation == "add":
                change = await self._service.change(self._user_id, operation, title=arguments["title"])
            else:
                change = await self._service.change(
                    self._user_id, operation, item_id=int(arguments["item_id"])
                )
        except TodoInputError as exc:
            change = TodoChange(str(exc), False)
        applied = f"#{change.item_id} · {change.message}" if change.ok else None
        return json.dumps(asdict(change), ensure_ascii=False), applied
