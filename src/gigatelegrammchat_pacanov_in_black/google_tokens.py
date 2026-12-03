"""Обновление пользовательского OAuth-токена для Google API."""

import asyncio
from time import monotonic

import httpx

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
TOKEN_TIMEOUT = 10.0


class GoogleAccessExpired(ValueError):
    """Google отклонил обновление доступа."""


class GoogleRefreshToken:
    def __init__(self, client: httpx.AsyncClient, client_id: str, secret: str, refresh_token: str) -> None:
        self._client = client
        self._credentials = {
            "client_id": client_id, "client_secret": secret,
            "refresh_token": refresh_token, "grant_type": "refresh_token",
        }
        self._access_token = ""
        self._expires = 0.0
        self._lock = asyncio.Lock()

    async def token(self) -> str:
        async with self._lock:
            now = monotonic()
            if self._access_token and now < self._expires - 60:
                return self._access_token
            response = await self._client.post(TOKEN_URL, data=self._credentials, timeout=TOKEN_TIMEOUT)
            if response.status_code in (400, 401):
                raise GoogleAccessExpired
            response.raise_for_status()
            data = response.json()
            access_token = data["access_token"]
            if not isinstance(access_token, str) or not access_token:
                raise ValueError("Google не выдал токен доступа.")
            self._expires = now + float(data.get("expires_in", 0))
            self._access_token = access_token
            return self._access_token
