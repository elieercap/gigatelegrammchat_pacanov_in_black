"""Привязка Google OAuth к личному чату Telegram."""

import base64
import hashlib
import secrets
from time import time
from urllib.parse import urlencode, urlsplit


from .gmail import GmailMailTools, READ_SCOPE, TOKEN_URL
from .gmail_setup import AUTH_URL


class GmailLink:
    def __init__(self, settings, repository, client):
        self.client_id = settings["GMAIL_OAUTH_CLIENT_ID"]
        self.secret = settings["GMAIL_OAUTH_CLIENT_SECRET"]
        self.redirect = settings["GMAIL_OAUTH_REDIRECT_URI"]
        uri = urlsplit(self.redirect)
        if (not self.client_id or not self.secret or uri.scheme != "https" or not uri.hostname
                or uri.username or uri.password or uri.path != "/auth/google" or uri.query or uri.fragment):
            raise ValueError("Проверьте клиент Gmail и публичный HTTPS-адрес /auth/google.")
        self.db = repository
        self.client = client

    def begin(self, user_id):
        owner = self.db._user_scope(user_id)
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        with self.db._connection() as db:
            db.execute("DELETE FROM gmail_pending WHERE expires <= ?", (time(),))
            db.execute("INSERT OR IGNORE INTO users (id) VALUES (?)", (owner,))
            db.execute("INSERT OR REPLACE INTO gmail_pending VALUES (?, ?, ?, ?, ?)",
                       (owner, state, "start", self.db._encrypt({"verifier": verifier}), time() + 600))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        return AUTH_URL + "?" + urlencode({
            "client_id": self.client_id, "redirect_uri": self.redirect, "scope": READ_SCOPE,
            "response_type": "code", "access_type": "offline", "prompt": "consent",
            "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        })

    async def callback(self, state, code):
        with self.db._connection() as db:
            row = db.execute("UPDATE gmail_pending SET phase='exchange' WHERE nonce=? AND phase='start' "
                             "AND expires>? RETURNING payload", (state, time())).fetchone()
        if not row or not code:
            raise ValueError("Ссылка истекла. Начните заново командой /gmail.")
        response = await self.client.post(TOKEN_URL, data={
            "client_id": self.client_id, "client_secret": self.secret, "redirect_uri": self.redirect,
            "grant_type": "authorization_code", "code": code,
            "code_verifier": self.db._decrypt(row[0])["verifier"],
        }, timeout=12)
        response.raise_for_status()
        tokens = response.json()
        if not tokens.get("refresh_token") or READ_SCOPE not in tokens.get("scope", "").split():
            raise ValueError("Google не предоставил чтение Gmail. Повторите /gmail.")
        receipt = secrets.token_urlsafe(18)
        with self.db._connection() as db:
            changed = db.execute("UPDATE gmail_pending SET phase='confirm', nonce=?, payload=? "
                                 "WHERE nonce=? AND phase='exchange' AND expires>?",
                                 (receipt, self.db._encrypt({"token": tokens["refresh_token"]}), state, time()))
            if not changed.rowcount:
                raise ValueError("Ссылка истекла. Повторите /gmail.")
        return receipt

    def confirm(self, user_id, receipt):
        owner = self.db._user_scope(user_id)
        with self.db._connection() as db:
            row = db.execute("DELETE FROM gmail_pending WHERE owner=? AND phase='confirm' AND nonce=? "
                             "AND expires>? RETURNING payload", (owner, receipt, time())).fetchone()
            if row:
                db.execute("INSERT OR REPLACE INTO gmail_accounts VALUES (?, ?)", (owner, row[0]))
        return bool(row)

    def mail_for(self, user_id):
        with self.db._connection() as db:
            row = db.execute("SELECT payload FROM gmail_accounts WHERE owner=?",
                             (self.db._user_scope(user_id),)).fetchone()
        if row:
            return GmailMailTools(self.client, self.client_id, self.secret, self.db._decrypt(row[0])["token"])
