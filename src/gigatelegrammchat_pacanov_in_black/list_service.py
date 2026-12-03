"""Личные списки и привязанные к владельцу инструменты модели."""

import asyncio
import json
from dataclasses import asdict, dataclass
from typing import Literal

from .agent_protocol import MAX_ITEM_ID, MAX_ITEM_TITLE, MAX_LIST_PAGE, ListKind, ListOperation, Stage
from .repository import ListItem, SQLiteRepository

PAGE_SIZE = 7
MAX_BATCH_SIZE = 20
LIST_NAMES = {"todo": "Список дел", "shopping": "Список покупок"}
CHANGE_MESSAGES = {
    "todo": {
        "add": "Задача добавлена.",
        "complete": "Задача выполнена.",
        "reopen": "Задача снова в работе.",
        "delete": "Задача удалена.",
        "missing": "Задача не найдена.",
    },
    "shopping": {
        "add": "Покупка добавлена.",
        "complete": "Покупка отмечена купленной.",
        "reopen": "Покупка снова к покупке.",
        "delete": "Покупка удалена.",
        "missing": "Покупка не найдена.",
    },
}


class ListInputError(ValueError):
    """Некорректный параметр элемента списка."""


@dataclass(frozen=True)
class ListPage:
    items: list[ListItem]
    page: int
    pages: int


@dataclass(frozen=True)
class ListChange:
    message: str
    ok: bool
    item_id: int | None = None
    title: str | None = None


class ListService:
    def __init__(self, repository: SQLiteRepository) -> None:
        self.repository = repository

    async def list(
        self, kind: ListKind, user_id: int, page: int = 1, *, query: str = ""
    ) -> ListPage:
        query = " ".join(query.casefold().split())
        items, count = await asyncio.to_thread(
            self.repository.list_items, kind, user_id, PAGE_SIZE, (page - 1) * PAGE_SIZE, query
        )
        pages = max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)
        if page > pages:
            return await self.list(kind, user_id, pages, query=query)
        return ListPage(items, page, pages)

    async def add(self, kind: ListKind, user_id: int, titles: list[str]) -> list[int]:
        clean_titles = [" ".join(title.split()) for title in titles]
        if not 1 <= len(clean_titles) <= MAX_BATCH_SIZE:
            raise ListInputError(f"За один вызов можно добавить от 1 до {MAX_BATCH_SIZE} позиций.")
        if any(not 1 <= len(title) <= MAX_ITEM_TITLE for title in clean_titles):
            raise ListInputError(f"Название должно содержать от 1 до {MAX_ITEM_TITLE} символов.")
        return await asyncio.to_thread(self.repository.add_list_items, kind, user_id, clean_titles)

    async def change(
        self, kind: ListKind, user_id: int, operation: ListOperation, *,
        title: str = "", item_id: int = 0,
    ) -> ListChange:
        messages = CHANGE_MESSAGES[kind]
        if operation == "add":
            (item_id,) = await self.add(kind, user_id, [title])
            return ListChange(messages[operation], True, item_id, " ".join(title.split()))
        if operation in ("complete", "reopen"):
            stored_title = await asyncio.to_thread(
                self.repository.set_list_item_done, kind, user_id, item_id, operation == "complete"
            )
        elif operation == "delete":
            stored_title = await asyncio.to_thread(self.repository.delete_list_item, kind, user_id, item_id)
        else:
            raise ListInputError("Выбери действие со списком.")
        if stored_title is not None:
            return ListChange(messages[operation], True, item_id, stored_title)
        return ListChange(messages["missing"], False)


ToolOperation = ListOperation | Literal["add_many"]
_LIST_TOOLS: dict[str, tuple[ListKind, ToolOperation, str]] = {
    "get_todo_list": ("todo", "list", "Прочитать список дел по страницам или найти задачи по части названия (query)."),
    "add_to_todo_list": ("todo", "add", "Добавить одну задачу с указанным названием."),
    "add_todo_items": ("todo", "add_many", "Добавить несколько отдельных задач одним вызовом."),
    "complete_todo_item": ("todo", "complete", "Отметить указанную задачу выполненной."),
    "reopen_todo_item": ("todo", "reopen", "Вернуть указанную задачу в работу."),
    "delete_todo_item": ("todo", "delete", "Удалить указанную задачу по явной просьбе пользователя."),
    "get_shopping_list": ("shopping", "list", "Прочитать список покупок по страницам или найти позиции по части названия (query)."),
    "add_to_shopping_list": ("shopping", "add", "Добавить одну покупку. Сохрани указанное количество."),
    "add_shopping_items": ("shopping", "add_many", "Добавить несколько отдельных покупок. Сохрани количества."),
    "complete_shopping_item": ("shopping", "complete", "Отметить указанную позицию купленной."),
    "reopen_shopping_item": ("shopping", "reopen", "Вернуть указанную позицию к покупке."),
    "delete_shopping_item": ("shopping", "delete", "Удалить указанную покупку по явной просьбе пользователя."),
}
_TITLE = {"type": "string", "minLength": 1, "maxLength": MAX_ITEM_TITLE}
_TOOL_FIELDS = {
    "list": {
        "page": {"type": "integer", "minimum": 1, "maximum": MAX_LIST_PAGE},
        "query": _TITLE,
    },
    "add": {"title": _TITLE},
    "add_many": {"titles": {"type": "array", "minItems": 1, "maxItems": MAX_BATCH_SIZE, "items": _TITLE}},
}
_ITEM_ID = {"item_id": {"type": "integer", "minimum": 1, "maximum": MAX_ITEM_ID}}
_STAGES = {
    "todo": (Stage.TODO_READ, Stage.TODO_WRITE),
    "shopping": (Stage.SHOPPING_READ, Stage.SHOPPING_WRITE),
}


class UserListTools:
    def __init__(self, service: ListService, user_id: int) -> None:
        self._service = service
        self._user_id = user_id

    @property
    def descriptors(self) -> list[dict]:
        tools = []
        for name, (_, operation, description) in _LIST_TOOLS.items():
            properties = _TOOL_FIELDS.get(operation, _ITEM_ID)
            tools.append({
                "name": name,
                "description": description,
                "inputSchema": {
                    "type": "object",
                    "properties": properties,
                    "required": [] if operation == "list" else list(properties),
                    "additionalProperties": False,
                },
            })
        return tools

    def stage(self, name: str) -> Stage:
        kind, operation, _ = _LIST_TOOLS[name]
        read, write = _STAGES[kind]
        return read if operation == "list" else write

    async def call(self, name: str, arguments: dict) -> tuple[str, str]:
        kind, operation, _ = _LIST_TOOLS[name]
        if operation == "list":
            page = await self._service.list(
                kind, self._user_id, int(arguments.get("page", 1)), query=arguments.get("query", "")
            )
            lines = [LIST_NAMES[kind]]
            if page.items:
                lines.extend(
                    f"{'✅' if item.done else '▫️'} {item.title} (#{item.id})" for item in page.items
                )
            else:
                lines.append("Подходящих позиций нет.")
            if page.pages > 1:
                lines.append(f"Страница {page.page} из {page.pages}.")
            return json.dumps(asdict(page), ensure_ascii=False), "\n".join(lines)
        try:
            if operation == "add_many":
                titles = arguments["titles"]
                ids = await self._service.add(kind, self._user_id, titles)
                items = [
                    {"id": item_id, "title": title}
                    for item_id, title in zip(ids, titles, strict=True)
                ]
                summary = f"{LIST_NAMES[kind]} · Добавлено: " + ", ".join(
                    f"{item['title']} (#{item['id']})" for item in items
                )
                return json.dumps({"ok": True, "items": items}, ensure_ascii=False), summary
            change = await self._service.change(
                kind, self._user_id, operation, title=arguments.get("title", ""),
                item_id=int(arguments.get("item_id", 0)),
            )
        except ListInputError as exc:
            change = ListChange(str(exc), False)
        report = change.message
        if change.ok:
            report += f" {change.title} (#{change.item_id})"
        return json.dumps(asdict(change), ensure_ascii=False), report
