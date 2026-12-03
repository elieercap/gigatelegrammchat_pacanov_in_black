"""Однократная локальная авторизация Gmail для Telegram-ассистента."""

import argparse
import base64
import hashlib
import json
import secrets
import shutil
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from dotenv import set_key

from .gmail import GMAIL_API, GMAIL_FIELDS, HTTP_TIMEOUT, READ_SCOPE, TOKEN_URL

REDIRECT_URI = "http://localhost:3000/auth/google"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"


def _receive_code(client_id: str, verifier: str) -> str:
    state = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    query = urlencode({
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": READ_SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    callback: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *args) -> None:
            # Строка запроса содержит одноразовый код.
            pass

        def do_GET(self) -> None:
            url = urlsplit(self.path)
            params = parse_qs(url.query)
            if url.path != "/auth/google" or not secrets.compare_digest(
                params.get("state", [""])[0].encode(), state.encode()
            ):
                self.send_error(404)
                return
            callback["code"] = params.get("code", [""])[0]
            text = "Ответ Google получен. Вернитесь в терминал, чтобы увидеть результат."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(text.encode())

    with HTTPServer(("127.0.0.1", 3000), Handler) as server:
        server.timeout = 1
        print(
            "Откройте ссылку и подтвердите чтение Gmail в нужном аккаунте:\n"
            f"{AUTH_URL}?{query}",
            flush=True,
        )
        deadline = time.monotonic() + 300
        while "code" not in callback and time.monotonic() < deadline:
            server.handle_request()
    if not callback.get("code"):
        raise ValueError("Google не выдал код доступа.")
    return callback["code"]


def _save_credentials(path: Path, values: dict[str, str]) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        draft = Path(file.name)
    try:
        if path.exists():
            shutil.copyfile(path, draft)
        for key, value in values.items():
            set_key(draft, key, value, encoding="utf-8")
        draft.replace(path)
    finally:
        draft.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client_json", type=Path, help="Скачанный JSON OAuth-клиента Google")
    args = parser.parse_args()
    try:
        config = json.loads(args.client_json.read_text(encoding="utf-8-sig"))["web"]
        client_id, client_secret = config["client_id"], config["client_secret"]
        if REDIRECT_URI not in config.get("redirect_uris", []):
            sys.exit(f"Добавьте {REDIRECT_URI} в разрешённые URI OAuth-клиента и скачайте JSON заново.")
    except (OSError, KeyError, TypeError, ValueError):
        sys.exit("Не удалось прочитать JSON OAuth-клиента типа «Веб-приложение».")

    verifier = secrets.token_urlsafe(64)
    try:
        code = _receive_code(client_id, verifier)
        with httpx.Client(timeout=HTTP_TIMEOUT) as client:
            response = client.post(TOKEN_URL, data={
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": REDIRECT_URI,
                "grant_type": "authorization_code",
            })
            response.raise_for_status()
            tokens = response.json()
            refresh_token = tokens["refresh_token"]
            if READ_SCOPE not in tokens.get("scope", "").split():
                sys.exit("Google не предоставил разрешение на чтение Gmail.")
            profile = client.get(
                f"{GMAIL_API}/profile",
                headers={"Authorization": f"Bearer {tokens['access_token']}"},
                params={"fields": "emailAddress"},
            )
            profile.raise_for_status()
        _save_credentials(Path(".env").resolve(), dict(zip(GMAIL_FIELDS, (client_id, client_secret, refresh_token))))
    except httpx.HTTPStatusError as exc:
        sys.exit(f"Google отклонил запрос ({exc.response.status_code}). Проверьте Gmail API и настройки OAuth.")
    except (OSError, KeyError, ValueError, httpx.RequestError):
        sys.exit("Не удалось завершить OAuth. Проверьте согласие, доступность порта 3000 и права записи .env.")

    print("Gmail API ответил успешно. Данные OAuth сохранены в .env.")


if __name__ == "__main__":
    main()

