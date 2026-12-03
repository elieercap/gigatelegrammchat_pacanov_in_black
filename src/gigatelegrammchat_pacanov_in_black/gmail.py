"""Чтение непрочитанных входящих через Gmail API."""

import asyncio
import html
import re
from collections.abc import Mapping
from datetime import datetime

import httpx

from .mail_tools import SNIPPET_LENGTH, TZ, WEEKDAYS_SHORT, MailError, UnreadMailTools

TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"
READ_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_FIELDS = ("GMAIL_OAUTH_CLIENT_ID", "GMAIL_OAUTH_CLIENT_SECRET", "GMAIL_OAUTH_REFRESH_TOKEN")
HTTP_TIMEOUT = 10.0


def _text(value: str, limit: int, fallback: str = "") -> str:
    return " ".join(html.unescape(value).split())[:limit].rstrip() or fallback


def _summarize(message: dict) -> dict[str, str]:
    headers = {
        header["name"].lower(): header["value"]
        for header in message.get("payload", {}).get("headers", [])
    }
    date = ""
    if timestamp := message.get("internalDate"):
        moment = datetime.fromtimestamp(int(timestamp) / 1000, TZ)
        date = f"{WEEKDAYS_SHORT[moment.weekday()]} {moment:%d.%m %H:%M}"
    return {
        "from": _text(headers.get("from", ""), 200, "неизвестный отправитель"),
        "subject": _text(headers.get("subject", ""), 300, "(без темы)"),
        "date": date,
        "snippet": _text(message.get("snippet", ""), SNIPPET_LENGTH),
    }


class GmailMailTools(UnreadMailTools):
    prompt = UnreadMailTools.prompt + " Если число непрочитанных приблизительное, явно укажи это."

    def __init__(
        self, client: httpx.AsyncClient, client_id: str, client_secret: str, refresh_token: str,
    ) -> None:
        self._client = client
        self._credentials = {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }

    @classmethod
    def from_settings(cls, values: Mapping[str, str], client: httpx.AsyncClient) -> "GmailMailTools":
        credentials = [values.get(name, "").strip() for name in GMAIL_FIELDS]
        if not all(credentials):
            raise ValueError(f"Задайте {', '.join(GMAIL_FIELDS)}.")
        return cls(client, *credentials)

    async def _fetch_unread(self, limit: int) -> dict:
        try:
            token = await self._refresh_access_token()
            headers = {"Authorization": f"Bearer {token}"}
            response = await self._client.get(
                f"{GMAIL_API}/messages",
                headers=headers,
                params={
                    "labelIds": ["INBOX", "UNREAD"],
                    "maxResults": limit,
                    "fields": "messages(id),nextPageToken,resultSizeEstimate",
                },
                timeout=HTTP_TIMEOUT,
            )
            response.raise_for_status()
            page = response.json()
            ids = [item["id"] for item in page.get("messages", [])][:limit]
            messages = await asyncio.gather(*(self._get_message(message_id, headers) for message_id in ids))
            emails = [_summarize(message) for message in messages if message is not None]
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 403):
                raise MailError("Gmail отклонил запрос. Проверьте согласие OAuth и доступность Gmail API.") from None
            raise MailError("Gmail временно недоступен.") from None
        except (httpx.RequestError, ValueError, KeyError, TypeError, OverflowError):
            raise MailError("Не удалось получить сводку из Gmail.") from None
        more = bool(page.get("nextPageToken"))
        return {
            "unread_total": max(len(ids), page.get("resultSizeEstimate") or 0) if more else len(emails),
            "unread_total_is_estimate": more,
            "shown": len(emails),
            "emails": emails,
        }

    async def _refresh_access_token(self) -> str:
        response = await self._client.post(TOKEN_URL, data=self._credentials, timeout=HTTP_TIMEOUT)
        if response.status_code in (400, 401):
            raise MailError("Доступ к Gmail истёк или отозван. Подключите аккаунт заново.")
        response.raise_for_status()
        return response.json()["access_token"]

    async def _get_message(self, message_id: str, headers: dict[str, str]) -> dict | None:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", message_id):
            raise MailError("Gmail вернул некорректный идентификатор письма.")
        response = await self._client.get(
            f"{GMAIL_API}/messages/{message_id}",
            headers=headers,
            params={
                "format": "full",
                "fields": "labelIds,internalDate,snippet,payload(headers)",
            },
            timeout=HTTP_TIMEOUT,
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        message = response.json()
        return message if {"INBOX", "UNREAD"}.issubset(message.get("labelIds", [])) else None

