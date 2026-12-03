"""Хранение агрегатов токенов и журнала событий в SQLite."""

import sqlite3
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .usage import ActivityEvent

EVENT_RETENTION_SECONDS = 30 * 24 * 60 * 60
REPORT_TZ = ZoneInfo("Asia/Yakutsk")
TOKEN_COLUMNS = "input_tokens, cached_tokens, output_tokens"
TOKEN_SUMS = ", ".join(f"COALESCE(SUM({name}), 0)" for name in TOKEN_COLUMNS.split(", "))


def initialize_usage(connection: sqlite3.Connection) -> None:
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS usage_subjects (
            id TEXT NOT NULL PRIMARY KEY,
            telegram_id BLOB,
            registered INTEGER NOT NULL,
            first_seen REAL NOT NULL,
            last_seen REAL NOT NULL,
            requests INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS usage_subjects_recent
            ON usage_subjects(last_seen DESC, id);
        CREATE TABLE IF NOT EXISTS model_usage (
            subject_id TEXT NOT NULL REFERENCES usage_subjects(id) ON DELETE CASCADE,
            source TEXT NOT NULL,
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            operation TEXT NOT NULL,
            calls INTEGER NOT NULL,
            successful_calls INTEGER NOT NULL,
            usage_calls INTEGER NOT NULL,
            cached_usage_calls INTEGER NOT NULL,
            input_tokens INTEGER NOT NULL,
            cached_tokens INTEGER NOT NULL,
            output_tokens INTEGER NOT NULL,
            PRIMARY KEY (subject_id, source, provider, model, operation)
        );
        CREATE TABLE IF NOT EXISTS activity_events (
            id INTEGER PRIMARY KEY,
            at REAL NOT NULL,
            subject_id TEXT REFERENCES usage_subjects(id) ON DELETE CASCADE,
            source TEXT NOT NULL,
            action TEXT NOT NULL,
            status TEXT NOT NULL,
            provider TEXT,
            model TEXT,
            tool TEXT,
            input_tokens INTEGER,
            cached_tokens INTEGER,
            output_tokens INTEGER
        );
        CREATE INDEX IF NOT EXISTS activity_events_recent ON activity_events(at DESC, id DESC);
        CREATE INDEX IF NOT EXISTS activity_events_subject
            ON activity_events(subject_id, at DESC, id DESC);
    """)


def append_activity(
    connection: sqlite3.Connection,
    event: ActivityEvent,
    details: list[ActivityEvent],
    subject_id: str | None,
    telegram_id: bytes | None,
    subject_version: float | None,
) -> None:
    if subject_id is not None:
        if subject_version is None:
            subject_version = begin_activity(connection, subject_id, telegram_id, event.source, event.at)
        updated = connection.execute(
            """UPDATE usage_subjects SET requests = requests + 1, last_seen = MAX(last_seen, ?)
               WHERE id = ? AND first_seen = ?""",
            (event.at, subject_id, subject_version),
        ).rowcount
        if updated == 0:
            # Удаление данных пользователя завершилось во время запроса.
            return
        for detail in details:
            if detail.provider is not None and detail.model is not None:
                _append_model_usage(connection, subject_id, detail)
    connection.executemany(
        """
        INSERT INTO activity_events (
            at, subject_id, source, action, status, provider, model, tool,
            input_tokens, cached_tokens, output_tokens
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                item.at, subject_id, item.source, item.action, item.status,
                item.provider, item.model, item.tool,
                item.input_tokens, item.cached_tokens, item.output_tokens,
            )
            for item in [*details, event]
        ],
    )


def begin_activity(
    connection: sqlite3.Connection, subject_id: str, telegram_id: bytes | None, source: str, at: float,
) -> float:
    return connection.execute(
        """
        INSERT INTO usage_subjects (id, telegram_id, registered, first_seen, last_seen)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET registered = MAX(registered, excluded.registered)
        RETURNING first_seen
        """,
        (subject_id, telegram_id, source == "telegram" and telegram_id is not None, at, at),
    ).fetchone()[0]


def _append_model_usage(
    connection: sqlite3.Connection, subject_id: str, event: ActivityEvent,
) -> None:
    connection.execute(
        """
        INSERT INTO model_usage VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(subject_id, source, provider, model, operation) DO UPDATE SET
            calls = calls + 1,
            successful_calls = successful_calls + excluded.successful_calls,
            usage_calls = usage_calls + excluded.usage_calls,
            cached_usage_calls = cached_usage_calls + excluded.cached_usage_calls,
            input_tokens = input_tokens + excluded.input_tokens,
            cached_tokens = cached_tokens + excluded.cached_tokens,
            output_tokens = output_tokens + excluded.output_tokens
        """,
        (
            subject_id, event.source, event.provider, event.model, event.action,
            event.status == "ok", event.input_tokens is not None or event.output_tokens is not None,
            event.cached_tokens is not None,
            event.input_tokens or 0, event.cached_tokens or 0, event.output_tokens or 0,
        ),
    )


def _tokens(inputs: int, cached: int, outputs: int) -> dict[str, int]:
    return {"input_tokens": inputs, "cached_tokens": cached, "output_tokens": outputs}


def usage_report(
    connection: sqlite3.Connection,
    decode_id: Callable[[bytes], str],
    *,
    offset: int,
    limit: int,
    user_scope: str | None,
    today: date,
    days: int,
) -> dict:
    connection.row_factory = sqlite3.Row
    counts = connection.execute(
        "SELECT COALESCE(SUM(registered), 0), COALESCE(SUM(requests), 0) FROM usage_subjects"
    ).fetchone()
    totals = connection.execute(f"SELECT {TOKEN_SUMS} FROM model_usage").fetchone()
    where = "telegram_id IS NOT NULL"
    args = ()
    if user_scope is not None:
        where += " AND id = ?"
        args = (user_scope,)
    matched = connection.execute(f"SELECT COUNT(*) FROM usage_subjects WHERE {where}", args).fetchone()[0]
    users = connection.execute(
        f"SELECT * FROM usage_subjects WHERE {where} ORDER BY last_seen DESC, id LIMIT ? OFFSET ?",
        (*args, limit, offset),
    ).fetchall()
    anonymous = connection.execute("SELECT requests FROM usage_subjects WHERE id = ''").fetchone()
    summaries = {
        row["id"]: _subject_summary(row["requests"])
        | {
            "telegram_user_id": decode_id(row["telegram_id"]),
            "registered": bool(row["registered"]),
            "first_seen": row["first_seen"],
            "last_seen": row["last_seen"],
        }
        for row in users
    }
    unattributed = _subject_summary(anonymous["requests"] if anonymous else 0)
    scopes = {**summaries, "": unattributed}
    placeholders = ", ".join("?" for _ in scopes)
    models = connection.execute(
        f"SELECT * FROM model_usage WHERE subject_id IN ({placeholders}) ORDER BY calls DESC, "
        "source, provider, model, operation",
        tuple(scopes),
    )
    for model in models:
        item = dict(model)
        summary = scopes[item.pop("subject_id")]
        summary["models"].append(item)
        for key in TOKEN_COLUMNS.split(", "):
            summary[key] += item[key]
    event_where = "WHERE e.subject_id = ?" if user_scope is not None else ""
    events = connection.execute(
        f"""
        SELECT e.at, e.source, e.action, e.status, e.provider, e.model, e.tool,
            e.input_tokens, e.cached_tokens, e.output_tokens, s.telegram_id
        FROM activity_events e LEFT JOIN usage_subjects s ON s.id = e.subject_id
        {event_where}
        ORDER BY e.at DESC, e.id DESC LIMIT 150
        """,
        args,
    )
    return {
        "telegram_user_count": counts[0],
        "matched_user_count": matched,
        "total_requests": counts[1],
        **_tokens(*totals),
        **_usage_charts(connection, today, days, user_scope),
        "users": list(summaries.values()),
        "unattributed": unattributed,
        "events": [
            {key: event[key] for key in event.keys() if key != "telegram_id"}
            | {"telegram_user_id": decode_id(event["telegram_id"]) if event["telegram_id"] else None}
            for event in events
        ],
    }


def _subject_summary(requests: int) -> dict:
    return {"requests": requests, **_tokens(0, 0, 0), "models": []}


def _usage_charts(
    connection: sqlite3.Connection, today: date, days: int, user_scope: str | None,
) -> dict:
    first_day = today - timedelta(days=days - 1)
    dates = [first_day + timedelta(days=index) for index in range(days)]
    boundaries = [
        datetime.combine(day, time.min, REPORT_TZ).timestamp()
        for day in [*dates, today + timedelta(days=1)]
    ]
    points = {day.isoformat(): {"date": day.isoformat(), **_tokens(0, 0, 0), "calls": 0} for day in dates}
    windows = [(day, boundaries[index], boundaries[index + 1]) for index, day in enumerate(points)]
    placeholders = ", ".join("(?, ?, ?)" for _ in windows)
    args = [value for window in windows for value in window]
    where = "subject_id IS NOT NULL"
    if user_scope is not None:
        where = "subject_id = ?"
        args.append(user_scope)
    rows = connection.execute(
        f"""
        WITH windows(day, starts_at, ends_at) AS (VALUES {placeholders})
        SELECT w.day, e.provider, COUNT(*) AS calls, {TOKEN_SUMS}
        FROM windows w JOIN activity_events e ON e.at >= w.starts_at AND e.at < w.ends_at
        WHERE {where} AND e.provider IS NOT NULL AND e.model IS NOT NULL
        GROUP BY w.day, e.provider
        """,
        args,
    )
    providers = Counter()
    for day, provider, calls, inputs, cached, outputs in rows:
        for field, value in _tokens(inputs, cached, outputs).items():
            points[day][field] += value
        points[day]["calls"] += calls
        providers[provider] += calls
    return {
        "days": days,
        "series": list(points.values()),
        "providers": [{"provider": provider, "calls": calls}
                      for provider, calls in sorted(providers.items(), key=lambda item: (-item[1], item[0]))],
    }
