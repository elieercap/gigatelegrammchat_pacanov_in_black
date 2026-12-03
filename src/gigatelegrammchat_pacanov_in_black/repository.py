"""Хранение зашифрованных данных ассистента в SQLite."""

import hmac
import json
import os
import sqlite3
from base64 import urlsafe_b64decode
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import mkstemp

from cryptography.fernet import Fernet

from .agent_protocol import REPLY_BUTTON_TOOL, ListKind

MAX_PENDING_CONFIRMATIONS = 100
LIST_TABLES: dict[ListKind, str] = {"todo": "todo_list", "shopping": "shopping_list"}


@dataclass(frozen=True)
class ListItem:
    id: int
    title: str
    done: bool


class SQLiteRepository:
    def __init__(self, path: Path, key: str = "") -> None:
        self.path = path
        self._configured_key = key.strip()
        self._cipher: Fernet
        self._scope_key: bytes

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA secure_delete = ON")
            yield connection

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        key = self._load_key()
        cipher = Fernet(key)
        scope_key = hmac.digest(urlsafe_b64decode(key), b"GigaBot Telegram scope", "sha256")
        key_check = hmac.digest(scope_key, b"GigaBot database key check", "sha256")
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)

        with self._connection() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS assistant_metadata (
                    name TEXT NOT NULL PRIMARY KEY,
                    value BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT NOT NULL PRIMARY KEY
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT NOT NULL PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS sessions_user_id ON sessions(user_id);
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    payload BLOB NOT NULL
                );
                CREATE INDEX IF NOT EXISTS messages_session_id ON messages(session_id);
                CREATE TABLE IF NOT EXISTS pending_confirmations (
                    confirmation_id TEXT NOT NULL PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    chat_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    arguments BLOB NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shopping_list (
                    id INTEGER PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    title BLOB NOT NULL,
                    done INTEGER NOT NULL DEFAULT 0 CHECK (done IN (0, 1))
                );
                CREATE TABLE IF NOT EXISTS todo_list (
                    id INTEGER PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    title BLOB NOT NULL,
                    done INTEGER NOT NULL DEFAULT 0 CHECK (done IN (0, 1))
                );
                CREATE INDEX IF NOT EXISTS todo_list_user_id_id
                    ON todo_list(user_id, id DESC);
                CREATE INDEX IF NOT EXISTS shopping_list_user_id_id
                    ON shopping_list(user_id, id DESC);
                CREATE TABLE IF NOT EXISTS user_preferences (
                    user_id TEXT NOT NULL PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                    payload BLOB NOT NULL
                );
            """)
            connection.execute(
                "INSERT OR IGNORE INTO assistant_metadata (name, value) VALUES ('key_check', ?)",
                (key_check,),
            )
            (stored_check,) = connection.execute(
                "SELECT value FROM assistant_metadata WHERE name = 'key_check'"
            ).fetchone()
            if not hmac.compare_digest(stored_check, key_check):
                raise ValueError("Ключ шифрования не соответствует базе ассистента.")
            for kind, table in LIST_TABLES.items():
                connection.execute(
                    f"""INSERT INTO assistant_metadata (name, value)
                        VALUES (?, (SELECT COALESCE(MAX(id), 0) FROM {table}))
                        ON CONFLICT(name) DO UPDATE SET value =
                            MAX(CAST(value AS INTEGER), CAST(excluded.value AS INTEGER))""",
                    (f"{kind}_id",),
                )
        self._cipher = cipher
        self._scope_key = scope_key

    def add_list_items(self, kind: ListKind, user_id: int, titles: list[str]) -> list[int]:
        table = LIST_TABLES[kind]
        owner = self._user_scope(user_id)
        payloads = [self._encrypt({"title": title}) for title in titles]
        with self._connection() as connection:
            connection.execute("INSERT OR IGNORE INTO users (id) VALUES (?)", (owner,))
            (last_id,) = connection.execute(
                "UPDATE assistant_metadata SET value = CAST(value AS INTEGER) + ? "
                "WHERE name = ? RETURNING CAST(value AS INTEGER)",
                (len(titles), f"{kind}_id"),
            ).fetchone()
            ids = list(range(last_id - len(titles) + 1, last_id + 1))
            connection.executemany(
                f"INSERT INTO {table} (id, user_id, title) VALUES (?, ?, ?)",
                [(item_id, owner, payload) for item_id, payload in zip(ids, payloads, strict=True)],
            )
        return ids

    def list_items(
        self, kind: ListKind, user_id: int, limit: int, offset: int, query: str = ""
    ) -> tuple[list[ListItem], int]:
        table = LIST_TABLES[kind]
        owner = self._user_scope(user_id)
        if query:
            items = []
            count = 0
            with self._connection() as connection:
                rows = connection.execute(
                    f"SELECT id, title, done FROM {table} WHERE user_id = ? ORDER BY id DESC",
                    (owner,),
                )
                for item_id, encrypted, done in rows:
                    title = self._decrypt(encrypted)["title"]
                    if query not in title.casefold():
                        continue
                    if offset <= count < offset + limit:
                        items.append(ListItem(item_id, title, bool(done)))
                    count += 1
            return items, count
        with self._connection() as connection:
            connection.execute("BEGIN")
            total = connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE user_id = ?", (owner,)
            ).fetchone()[0]
            rows = connection.execute(
                f"SELECT id, title, done FROM {table} WHERE user_id = ? "
                "ORDER BY id DESC LIMIT ? OFFSET ?",
                (owner, limit, offset),
            ).fetchall()
        return [
            ListItem(id=item_id, title=self._decrypt(title)["title"], done=bool(done))
            for item_id, title, done in rows
        ], total

    def set_list_item_done(self, kind: ListKind, user_id: int, item_id: int, done: bool) -> str | None:
        table = LIST_TABLES[kind]
        with self._connection() as connection:
            row = connection.execute(
                f"UPDATE {table} SET done = ? WHERE id = ? AND user_id = ? RETURNING title",
                (int(done), item_id, self._user_scope(user_id)),
            ).fetchone()
            return self._decrypt(row[0])["title"] if row else None

    def delete_list_item(self, kind: ListKind, user_id: int, item_id: int) -> str | None:
        table = LIST_TABLES[kind]
        with self._connection() as connection:
            row = connection.execute(
                f"DELETE FROM {table} WHERE id = ? AND user_id = ? RETURNING title",
                (item_id, self._user_scope(user_id)),
            ).fetchone()
            return self._decrypt(row[0])["title"] if row else None

    def _load_key(self) -> bytes:
        if self._configured_key:
            return self._configured_key.encode("ascii")
        key_path = self.path.with_name(f"{self.path.name}.key")
        try:
            return key_path.read_bytes().strip()
        except FileNotFoundError:
            pass

        if self.path.is_file() and self.path.stat().st_size:
            try:
                return key_path.read_bytes().strip()
            except FileNotFoundError:
                raise ValueError("Отсутствует ключ шифрования существующей базы ассистента.") from None

        fd, temporary_path = mkstemp(dir=key_path.parent, prefix=f".{key_path.name}.")
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(Fernet.generate_key() + b"\n")
                file.flush()
                os.fsync(file.fileno())
            # Публикуем готовый ключ, сохраняя файл, созданный параллельным процессом.
            with suppress(FileExistsError):
                os.link(temporary_path, key_path)
        finally:
            os.unlink(temporary_path)
        return key_path.read_bytes().strip()

    def _user_scope(self, user_id: int) -> str:
        return hmac.digest(self._scope_key, f"user:{user_id}".encode(), "sha256").hex()

    def _chat_scope(self, user_id: int, chat_id: int) -> str:
        return hmac.digest(self._scope_key, f"chat:{user_id}:{chat_id}".encode(), "sha256").hex()

    def _encrypt(self, value: dict) -> bytes:
        return self._cipher.encrypt(json.dumps(value, ensure_ascii=False, allow_nan=False).encode())

    def _decrypt(self, value: bytes) -> dict:
        return json.loads(self._cipher.decrypt(value))

    def append_exchange(
        self, user_id: int, chat_id: int, user_message: str, assistant_message: str, now: float
    ) -> None:
        owner = self._user_scope(user_id)
        session = self._chat_scope(user_id, chat_id)
        messages = [
            self._encrypt({"role": "user", "content": user_message, "created_at": now}),
            self._encrypt({"role": "assistant", "content": assistant_message, "created_at": now}),
        ]
        with self._connection() as connection:
            connection.execute("INSERT OR IGNORE INTO users (id) VALUES (?)", (owner,))
            connection.execute(
                "INSERT OR IGNORE INTO sessions (id, user_id) VALUES (?, ?)", (session, owner)
            )
            connection.executemany(
                "INSERT INTO messages (session_id, payload) VALUES (?, ?)",
                [(session, payload) for payload in messages],
            )

    def history(self, user_id: int, chat_id: int, limit: int) -> list[dict]:
        if limit <= 0:
            return []
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT payload FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                (self._chat_scope(user_id, chat_id), limit),
            ).fetchall()
        return [self._decrypt(payload) for (payload,) in reversed(rows)]

    def show_transcript(self, user_id: int) -> bool:
        """Return whether the user wants transcript text; new users default to enabled."""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT payload FROM user_preferences WHERE user_id = ?",
                (self._user_scope(user_id),),
            ).fetchone()
        if row is None:
            return True
        return bool(self._decrypt(row[0])["show_transcript"])

    def set_show_transcript(self, user_id: int, show: bool) -> None:
        owner = self._user_scope(user_id)
        payload = self._encrypt({"show_transcript": bool(show)})
        with self._connection() as connection:
            connection.execute("INSERT OR IGNORE INTO users (id) VALUES (?)", (owner,))
            connection.execute(
                """INSERT INTO user_preferences (user_id, payload) VALUES (?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET payload = excluded.payload""",
                (owner, payload),
            )

    def delete_user(self, user_id: int) -> None:
        with self._connection() as connection:
            connection.execute("DELETE FROM users WHERE id = ?", (self._user_scope(user_id),))

    def store_confirmation(
        self,
        confirmation_id: str,
        user_id: int,
        chat_id: int,
        name: str,
        arguments: dict,
        expires_at: float,
        now: float,
    ) -> None:
        owner = self._user_scope(user_id)
        chat = self._chat_scope(user_id, chat_id)
        encoded = self._encrypt(arguments)
        with self._connection() as connection:
            connection.execute("DELETE FROM pending_confirmations WHERE expires_at <= ?", (now,))
            connection.execute("INSERT OR IGNORE INTO users (id) VALUES (?)", (owner,))
            connection.execute(
                """
                INSERT INTO pending_confirmations
                    (confirmation_id, user_id, chat_id, name, arguments, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (confirmation_id, owner, chat, name, encoded, expires_at),
            )
            connection.execute(
                """
                DELETE FROM pending_confirmations
                WHERE rowid IN (
                    SELECT rowid FROM pending_confirmations
                    WHERE (name = ?) = ?
                    ORDER BY expires_at DESC, rowid DESC
                    LIMIT -1 OFFSET ?
                )
                """,
                (REPLY_BUTTON_TOOL, name == REPLY_BUTTON_TOOL, MAX_PENDING_CONFIRMATIONS),
            )

    def take_confirmation(
        self, confirmation_id: str, user_id: int, chat_id: int, now: float
    ) -> tuple[str, dict] | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                DELETE FROM pending_confirmations
                WHERE confirmation_id = ? AND user_id = ? AND chat_id = ? AND expires_at > ?
                    AND name != ?
                RETURNING name, arguments
                """,
                (
                    confirmation_id, self._user_scope(user_id), self._chat_scope(user_id, chat_id),
                    now, REPLY_BUTTON_TOOL,
                ),
            ).fetchone()
            if row is None:
                return None
            name, encoded = row
            return name, self._decrypt(encoded)

    def take_reply_option(
        self, choice_id: str, user_id: int, chat_id: int, index: int, now: float
    ) -> tuple[str, str] | None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT arguments FROM pending_confirmations
                WHERE confirmation_id = ? AND user_id = ? AND chat_id = ?
                    AND expires_at > ? AND name = ?
                """,
                (choice_id, self._user_scope(user_id), self._chat_scope(user_id, chat_id),
                 now, REPLY_BUTTON_TOOL),
            ).fetchone()
            if row is None:
                return None
            data = self._decrypt(row[0])
            if not 0 <= index < len(data["options"]):
                return None
            connection.execute(
                "DELETE FROM pending_confirmations WHERE confirmation_id = ?", (choice_id,)
            )
            return data["message"], data["options"][index]

    def clear_confirmations(self) -> None:
        with self._connection() as connection:
            connection.execute("DELETE FROM pending_confirmations WHERE name != ?", (REPLY_BUTTON_TOOL,))

    def status(self, now: float) -> dict[str, str | int]:
        with self._connection() as connection:
            users, sessions, messages, pending, shopping, todo = connection.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM users),
                    (SELECT COUNT(*) FROM sessions),
                    (SELECT COUNT(*) FROM messages),
                    (SELECT COUNT(*) FROM pending_confirmations WHERE expires_at > ? AND name != ?),
                    (SELECT COUNT(*) FROM shopping_list),
                    (SELECT COUNT(*) FROM todo_list)
                """,
                (now, REPLY_BUTTON_TOOL),
            ).fetchone()
        return {
            "status": "ok",
            "users": users,
            "sessions": sessions,
            "messages": messages,
            "pending_confirmations": pending,
            "shopping_items": shopping,
            "todo_items": todo,
        }
