"""Хранение зашифрованных данных ассистента в SQLite."""

import hmac
import json
import os
import sqlite3
from base64 import urlsafe_b64decode
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import mkstemp
from time import time

from cryptography.fernet import Fernet

from .agent_protocol import REPLY_BUTTON_TOOL, ListKind
from .usage import ActivityEvent
from .usage_store import (
    EVENT_RETENTION_SECONDS, REPORT_TZ, append_activity, begin_activity, initialize_usage, usage_report,
)

MAX_PENDING_CONFIRMATIONS = 100
COMPLETED_TODO_RETENTION_SECONDS = 24 * 60 * 60
CONTEXT_RETENTION_SECONDS = 30 * 24 * 60 * 60
MAX_STORED_MESSAGES = 160
LIST_TABLES: dict[ListKind, str] = {"todo": "todo_list", "shopping": "shopping_list"}


@dataclass(frozen=True)
class ListItem:
    id: int
    title: str
    done: bool


@dataclass(frozen=True)
class ChatContext:
    summary: str
    recent: list[dict]
    older: list[dict]
    through_id: int | None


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
                CREATE TABLE IF NOT EXISTS gmail_accounts (
                    owner TEXT NOT NULL PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                    payload BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS gmail_pending (
                    owner TEXT NOT NULL PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                    nonce TEXT NOT NULL UNIQUE,
                    phase TEXT NOT NULL,
                    payload BLOB NOT NULL,
                    expires REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS google_accounts (
                    owner TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    integration TEXT NOT NULL,
                    payload BLOB NOT NULL,
                    PRIMARY KEY (owner, integration)
                );
                INSERT OR IGNORE INTO google_accounts (owner, integration, payload)
                    SELECT owner, 'gmail', payload FROM gmail_accounts;
                CREATE TABLE IF NOT EXISTS google_pending (
                    owner TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    integration TEXT NOT NULL,
                    nonce TEXT NOT NULL UNIQUE,
                    phase TEXT NOT NULL,
                    payload BLOB NOT NULL,
                    expires REAL NOT NULL,
                    PRIMARY KEY (owner, integration)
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
                CREATE TABLE IF NOT EXISTS session_context (
                    session_id TEXT NOT NULL PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
                    summary BLOB,
                    last_activity REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS session_context_last_activity
                    ON session_context(last_activity);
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
                    done INTEGER NOT NULL DEFAULT 0 CHECK (done IN (0, 1)),
                    completed_at REAL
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
            initialize_usage(connection)
            connection.execute(
                "INSERT OR IGNORE INTO assistant_metadata (name, value) VALUES ('key_check', ?)",
                (key_check,),
            )
            (stored_check,) = connection.execute(
                "SELECT value FROM assistant_metadata WHERE name = 'key_check'"
            ).fetchone()
            if not hmac.compare_digest(stored_check, key_check):
                raise ValueError("Ключ шифрования не соответствует базе ассистента.")
            columns = {column[1] for column in connection.execute("PRAGMA table_info(todo_list)")}
            if "completed_at" not in columns:
                connection.execute("ALTER TABLE todo_list ADD COLUMN completed_at REAL")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS todo_list_completed_at "
                "ON todo_list(completed_at) WHERE completed_at IS NOT NULL"
            )
            connection.execute(
                "UPDATE todo_list SET completed_at = ? WHERE done = 1 AND completed_at IS NULL",
                (time(),),
            )
            latest = connection.execute(
                """
                SELECT sessions.id, messages.payload
                FROM sessions
                JOIN messages ON messages.id = (
                    SELECT id FROM messages WHERE session_id = sessions.id ORDER BY id DESC LIMIT 1
                )
                """
            ).fetchall()
            connection.executemany(
                """
                INSERT INTO session_context (session_id, last_activity) VALUES (?, ?)
                ON CONFLICT(session_id) DO UPDATE SET last_activity =
                    MAX(session_context.last_activity, excluded.last_activity)
                """,
                [(session, json.loads(cipher.decrypt(payload))["created_at"]) for session, payload in latest],
            )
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
        owner = self._user_scope(user_id)
        with self._connection() as connection:
            if kind == "todo":
                row = connection.execute(
                    """
                    UPDATE todo_list
                    SET done = ?, completed_at = CASE WHEN ? THEN COALESCE(completed_at, ?) END
                    WHERE id = ? AND user_id = ? RETURNING title
                    """,
                    (int(done), done, time(), item_id, owner),
                ).fetchone()
            else:
                row = connection.execute(
                    f"UPDATE {table} SET done = ? WHERE id = ? AND user_id = ? RETURNING title",
                    (int(done), item_id, owner),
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

    def begin_activity(self, source: str, user_id: int, at: float) -> float:
        scope = self._user_scope(user_id)
        telegram_id = self._encrypt({"telegram_id": str(user_id)})
        with self._connection() as connection:
            return begin_activity(connection, scope, telegram_id, source, at)

    def record_activity(
        self, event: ActivityEvent, details: list[ActivityEvent] | None = None,
        subject_version: float | None = None,
    ) -> None:
        if event.user_id is not None:
            scope = self._user_scope(event.user_id)
            telegram_id = self._encrypt({"telegram_id": str(event.user_id)})
        else:
            scope = "" if event.source in ("telegram", "admin_test") and event.action != "delete_data" else None
            telegram_id = None
        with self._connection() as connection:
            append_activity(connection, event, details or [], scope, telegram_id, subject_version)

    def usage_report(self, *, offset: int = 0, limit: int = 25, user_query: str = "", days: int = 7) -> dict:
        if days not in (7, 30):
            raise ValueError("Период отчёта должен составлять 7 или 30 дней.")
        today = datetime.fromtimestamp(time(), REPORT_TZ).date()
        query = user_query.strip()
        scope = None
        if query:
            scope = self._user_scope(int(query)) if query.isascii() and query.isdecimal() and len(query) <= 20 else "_"
        with self._connection() as connection:
            connection.execute("BEGIN")
            return usage_report(
                connection, lambda payload: self._decrypt(payload)["telegram_id"],
                offset=max(0, offset), limit=max(1, min(100, limit)), user_scope=scope,
                today=today, days=days,
            )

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
                """
                DELETE FROM sessions WHERE id = ? AND id IN (
                    SELECT session_id FROM session_context WHERE last_activity < ?
                )
                """,
                (session, now - CONTEXT_RETENTION_SECONDS),
            )
            connection.execute(
                "INSERT OR IGNORE INTO sessions (id, user_id) VALUES (?, ?)", (session, owner)
            )
            connection.execute(
                """
                INSERT INTO session_context (session_id, last_activity) VALUES (?, ?)
                ON CONFLICT(session_id) DO UPDATE SET last_activity =
                    MAX(session_context.last_activity, excluded.last_activity)
                """,
                (session, now),
            )
            connection.executemany(
                "INSERT INTO messages (session_id, payload) VALUES (?, ?)",
                [(session, payload) for payload in messages],
            )
            connection.execute(
                """
                DELETE FROM messages WHERE session_id = ? AND id < (
                    SELECT id FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT 1 OFFSET ?
                )
                """,
                (session, session, MAX_STORED_MESSAGES - 1),
            )

    def chat_context(
        self, user_id: int, chat_id: int, now: float, recent_limit: int, batch_size: int, min_batch: int
    ) -> ChatContext:
        session = self._chat_scope(user_id, chat_id)
        with self._connection() as connection:
            connection.execute("BEGIN")
            row = connection.execute(
                "SELECT summary FROM session_context WHERE session_id = ? AND last_activity >= ?",
                (session, now - CONTEXT_RETENTION_SECONDS),
            ).fetchone()
            if row is None:
                return ChatContext("", [], [], None)
            summary = self._decrypt(row[0])["text"] if row[0] is not None else ""
            recent = connection.execute(
                "SELECT id, payload FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                (session, recent_limit),
            ).fetchall()
            older = []
            if len(recent) == recent_limit:
                older = connection.execute(
                    """
                    SELECT id, payload FROM messages
                    WHERE session_id = ? AND id < ? ORDER BY id LIMIT ?
                    """,
                    (session, recent[-1][0], batch_size),
                ).fetchall()
        if len(older) < min_batch:
            older = []
        return ChatContext(
            summary=summary,
            recent=[self._decrypt(payload) for _, payload in reversed(recent)],
            older=[self._decrypt(payload) for _, payload in older],
            through_id=older[-1][0] if older else None,
        )

    def compact_context(self, user_id: int, chat_id: int, through_id: int, summary: str) -> None:
        session = self._chat_scope(user_id, chat_id)
        encrypted = self._encrypt({"text": summary})
        with self._connection() as connection:
            updated = connection.execute(
                """
                UPDATE session_context SET summary = ?
                WHERE session_id = ? AND EXISTS (
                    SELECT 1 FROM messages WHERE session_id = ? AND id = ?
                )
                """,
                (encrypted, session, session, through_id),
            ).rowcount
            if updated:
                connection.execute(
                    "DELETE FROM messages WHERE session_id = ? AND id <= ?",
                    (session, through_id),
                )

    def reset_context(self, user_id: int, chat_id: int) -> None:
        session = self._chat_scope(user_id, chat_id)
        owner = self._user_scope(user_id)
        with self._connection() as connection:
            connection.execute("DELETE FROM sessions WHERE id = ?", (session,))
            connection.execute(
                "DELETE FROM pending_confirmations WHERE user_id = ? AND chat_id = ?", (owner, session)
            )

    def purge_expired_data(self, now: float) -> None:
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM sessions WHERE id IN (SELECT session_id FROM session_context WHERE last_activity < ?)",
                (now - CONTEXT_RETENTION_SECONDS,),
            )
            connection.execute("DELETE FROM pending_confirmations WHERE expires_at <= ?", (now,))
            connection.execute("DELETE FROM gmail_pending WHERE expires <= ?", (now,))
            connection.execute("DELETE FROM google_pending WHERE expires <= ?", (now,))
            connection.execute(
                "DELETE FROM todo_list WHERE done = 1 AND completed_at <= ?",
                (now - COMPLETED_TODO_RETENTION_SECONDS,),
            )
            connection.execute("DELETE FROM activity_events WHERE at < ?", (now - EVENT_RETENTION_SECONDS,))

    def store_google_link(self, user_id: int, integration: str, state: str, payload: dict, expires_at: float) -> None:
        owner = self._user_scope(user_id)
        encrypted = self._encrypt(payload)
        with self._connection() as connection:
            connection.execute("INSERT OR IGNORE INTO users (id) VALUES (?)", (owner,))
            connection.execute(
                """INSERT INTO google_pending (owner, integration, nonce, phase, payload, expires)
                   VALUES (?, ?, ?, 'start', ?, ?)
                   ON CONFLICT(owner, integration) DO UPDATE SET nonce = excluded.nonce, phase = excluded.phase,
                       payload = excluded.payload, expires = excluded.expires""",
                (owner, integration, state, encrypted, expires_at),
            )

    def claim_google_link(self, state: str, now: float) -> tuple[str, dict] | None:
        with self._connection() as connection:
            row = connection.execute(
                """UPDATE google_pending SET phase = 'exchange'
                   WHERE nonce = ? AND phase = 'start' AND expires > ? RETURNING integration, payload""",
                (state, now),
            ).fetchone()
        return (row[0], self._decrypt(row[1])) if row is not None else None

    def store_google_receipt(self, state: str, receipt: str, payload: dict, now: float) -> bool:
        encrypted = self._encrypt(payload)
        with self._connection() as connection:
            cursor = connection.execute(
                """UPDATE google_pending SET phase = 'confirm', nonce = ?, payload = ?
                   WHERE nonce = ? AND phase = 'exchange' AND expires > ?""",
                (receipt, encrypted, state, now),
            )
            return cursor.rowcount == 1

    def confirm_google_link(self, user_id: int, integration: str, receipt: str, client_id: str, now: float) -> bool:
        owner = self._user_scope(user_id)
        with self._connection() as connection:
            row = connection.execute(
                """DELETE FROM google_pending WHERE owner = ? AND integration = ? AND phase = 'confirm'
                   AND nonce = ? AND expires > ? RETURNING payload""",
                (owner, integration, receipt, now),
            ).fetchone()
            if row is None or self._decrypt(row[0]).get("client_id") != client_id:
                return False
            connection.execute(
                """INSERT INTO google_accounts (owner, integration, payload) VALUES (?, ?, ?)
                   ON CONFLICT(owner, integration) DO UPDATE SET payload = excluded.payload""",
                (owner, integration, row[0]),
            )
            return True

    def google_account(self, user_id: int, integration: str) -> dict | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT payload FROM google_accounts WHERE owner = ? AND integration = ?",
                (self._user_scope(user_id), integration),
            ).fetchone()
        return self._decrypt(row[0]) if row is not None else None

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
            scope = self._user_scope(user_id)
            connection.execute("DELETE FROM users WHERE id = ?", (scope,))
            connection.execute("DELETE FROM usage_subjects WHERE id = ?", (scope,))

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
    ) -> tuple[str, str, str] | None:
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
            return data["message"], data["options"][index], data.get("source", "")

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
