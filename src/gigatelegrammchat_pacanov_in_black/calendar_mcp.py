"""Клиент календарных инструментов MCP Streamable HTTP."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

import httpx
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from pydantic import ValidationError

CALENDAR_WRITE_TOOLS = frozenset({
    "create_calendar_event",
    "reschedule_calendar_event",
    "cancel_calendar_event",
})
CALENDAR_TOOLS = CALENDAR_WRITE_TOOLS | {"get_calendar_events"}
TIMEOUT_SECONDS = 12


class MCPError(Exception):
    """Ошибка подключения к календарю или обмена сообщениями MCP."""


class CalendarMCP:
    def __init__(self, url: str, token: str = "") -> None:
        try:
            endpoint = httpx.URL(url)
        except httpx.InvalidURL:
            raise ValueError("Укажите корректный HTTP(S) URL календарного сервера MCP.") from None
        if (
            endpoint.scheme not in {"http", "https"}
            or not endpoint.host
            or endpoint.userinfo
            or endpoint.fragment
        ):
            raise ValueError("Укажите корректный HTTP(S) URL календарного сервера MCP.")
        self._url = str(endpoint)
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[ClientSession]:
        try:
            async with (
                httpx.AsyncClient(headers=self._headers, timeout=TIMEOUT_SECONDS) as client,
                streamable_http_client(self._url, http_client=client) as (read, write, _),
                ClientSession(read, write, read_timeout_seconds=timedelta(seconds=TIMEOUT_SECONDS)) as session,
            ):
                await session.initialize()
                yield session
        except (McpError, httpx.HTTPError, ValidationError, ExceptionGroup, RuntimeError):
            raise MCPError("Календарный сервер MCP не выполнил запрос.") from None

    @staticmethod
    async def _calendar_tools(session: ClientSession) -> dict[str, types.Tool]:
        tools = {}
        seen_cursors = set()
        params = None
        for _ in range(100):
            result = await session.list_tools(params=params)
            for tool in result.tools:
                if tool.name not in CALENDAR_TOOLS:
                    continue
                if tool.name in tools:
                    raise MCPError("Сервер MCP повторил календарный инструмент в списке.")
                tools[tool.name] = tool
            cursor = result.nextCursor
            if cursor is None:
                return tools
            if cursor in seen_cursors:
                raise MCPError("Сервер MCP повторил страницу инструментов.")
            seen_cursors.add(cursor)
            params = types.PaginatedRequestParams(cursor=cursor)
        raise MCPError("Сервер MCP вернул слишком много страниц инструментов.")

    async def list_tools(self) -> list[dict]:
        async with self._session() as session:
            tools = await self._calendar_tools(session)
        return [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools.values()]

    async def call_tool(self, name: str, arguments: dict) -> dict:
        if name not in CALENDAR_TOOLS:
            raise MCPError("Этот инструмент MCP недоступен.")
        async with self._session() as session:
            if name not in await self._calendar_tools(session):
                raise MCPError("Календарный инструмент отсутствует на сервере MCP.")
            result = await session.call_tool(name, arguments)
        return result.model_dump(mode="json", by_alias=True, exclude_none=True)
