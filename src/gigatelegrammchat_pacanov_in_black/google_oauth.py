"""Google OAuth для подключения почты и календаря к личному чату Telegram."""

import asyncio
import base64
import hashlib
import re
import secrets
from collections.abc import Mapping
from time import time
from urllib.parse import urlencode, urlsplit

import httpx

from .agent_protocol import GoogleIntegration
from .gmail import GMAIL_FIELDS, GMAIL_REDIRECT_SETTING, READ_SCOPE, GmailMailTools
from .google_calendar import PERSONAL_EVENTS_SCOPE, PersonalGoogleCalendar
from .google_tokens import AUTH_URL, TOKEN_TIMEOUT, TOKEN_URL, GoogleRefreshToken
from .repository import SQLiteRepository

GOOGLE_CALLBACK_PATH = "/auth/google"
BOT_USERNAME_PATTERN = r"^[A-Za-z0-9_]{5,32}$"
LINK_TTL = 600
SCOPES: dict[GoogleIntegration, str] = {"gmail": READ_SCOPE, "calendar": PERSONAL_EVENTS_SCOPE}


class GoogleOAuth:
    def __init__(self, values: Mapping[str, str], repository: SQLiteRepository, client: httpx.AsyncClient) -> None:
        self.client_id, self.secret = (values.get(name, "").strip() for name in GMAIL_FIELDS[:2])
        self.redirect_uri = values.get(GMAIL_REDIRECT_SETTING, "").strip()
        uri = urlsplit(self.redirect_uri)
        if (not self.client_id or not self.secret or uri.scheme != "https" or not uri.hostname
                or uri.username is not None or uri.password is not None or uri.path != GOOGLE_CALLBACK_PATH
                or uri.query or uri.fragment):
            raise ValueError("Укажите секрет и ID клиента Google и публичный HTTPS-адрес /auth/google.")
        self._repository = repository
        self._client = client

    def begin(self, user_id: int, integration: GoogleIntegration, bot_username: str) -> str:
        if not re.fullmatch(BOT_USERNAME_PATTERN, bot_username):
            raise ValueError("Некорректное имя бота Telegram.")
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        payload = {"verifier": verifier, "bot_username": bot_username, "client_id": self.client_id}
        self._repository.store_google_link(user_id, integration, state, payload, time() + LINK_TTL)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        return AUTH_URL + "?" + urlencode({
            "client_id": self.client_id, "redirect_uri": self.redirect_uri, "scope": SCOPES[integration],
            "response_type": "code", "access_type": "offline", "prompt": "consent",
            "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        })

    async def callback(self, state: str, code: str) -> str:
        if not code or not re.fullmatch(r"[A-Za-z0-9_-]{43}", state):
            raise ValueError("Некорректный ответ Google.")
        claim = await asyncio.to_thread(self._repository.claim_google_link, state, time())
        if claim is None:
            raise ValueError("Ссылка истекла или уже использована.")
        integration, pending = claim
        scope_required = SCOPES.get(integration)
        if scope_required is None or pending.get("client_id") != self.client_id:
            raise ValueError("Настройки OAuth изменились.")

        response = await self._client.post(TOKEN_URL, data={
            "client_id": self.client_id, "client_secret": self.secret, "redirect_uri": self.redirect_uri,
            "grant_type": "authorization_code", "code": code, "code_verifier": pending["verifier"],
        }, timeout=TOKEN_TIMEOUT)
        response.raise_for_status()
        tokens = response.json()
        refresh_token = tokens.get("refresh_token") if isinstance(tokens, dict) else None
        scope = tokens.get("scope") if isinstance(tokens, dict) else None
        if (not isinstance(refresh_token, str) or not refresh_token
                or not isinstance(scope, str) or scope_required not in scope.split()):
            raise ValueError("Google не предоставил запрошенный доступ.")

        receipt = secrets.token_urlsafe(18)
        payload = {"token": refresh_token, "client_id": self.client_id, "connection_id": secrets.token_urlsafe(12)}
        saved = await asyncio.to_thread(self._repository.store_google_receipt, state, receipt, payload, time())
        if not saved:
            raise ValueError("Ссылка истекла или была заменена.")
        return f"https://t.me/{pending['bot_username']}?start={integration}_{receipt}"

    def confirm(self, user_id: int, integration: GoogleIntegration, receipt: str) -> bool:
        return self._repository.confirm_google_link(user_id, integration, receipt, self.client_id, time())

    def _account(self, user_id: int, integration: GoogleIntegration) -> dict | None:
        account = self._repository.google_account(user_id, integration)
        if account is None or account.get("client_id", self.client_id) != self.client_id:
            return None
        return account

    def mail_for(self, user_id: int) -> GmailMailTools | None:
        account = self._account(user_id, "gmail")
        if account is None:
            return None
        return GmailMailTools(self._client, self.client_id, self.secret, account["token"])

    def calendar_for(self, user_id: int) -> PersonalGoogleCalendar | None:
        account = self._account(user_id, "calendar")
        if account is None:
            return None
        tokens = GoogleRefreshToken(self._client, self.client_id, self.secret, account["token"])
        return PersonalGoogleCalendar(self._client, tokens, account["connection_id"])
