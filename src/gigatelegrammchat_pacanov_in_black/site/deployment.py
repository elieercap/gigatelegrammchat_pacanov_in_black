"""Метаданные релиза, который реально запущен, и история окружения."""

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

HISTORY_PATH = Path("/home/bot-data/deployments.json")
HISTORY_LIMIT = 20
REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
REVISION = re.compile(r"[0-9a-f]{7,64}")
ACTIONS_URL = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/[1-9][0-9]*")
RUN_ATTEMPT = re.compile(r"[1-9][0-9]*")
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


def _validated(value: object, pattern: re.Pattern[str]) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _current_release() -> tuple[str, dict[str, str | None]]:
    environment = os.getenv("GIGABOT_DEPLOYMENT_ENV")
    release = {"revision": _validated(os.getenv("GIGABOT_REVISION"), REVISION)}
    if environment not in ("development", "production"):
        return "local", release | {"ref": None, "actions_url": None, "run_attempt": None}
    return environment, release | {
        "ref": _validated(os.getenv("GIGABOT_DEPLOYMENT_REF"), REF),
        "actions_url": _validated(os.getenv("GIGABOT_ACTIONS_URL"), ACTIONS_URL),
        "run_attempt": _validated(os.getenv("GIGABOT_RUN_ATTEMPT"), RUN_ATTEMPT),
    }


def _read_history(path: Path) -> list[dict[str, str]]:
    try:
        history = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    if not isinstance(history, list):
        raise ValueError("Некорректная история деплоев.")
    fields = {
        "ref": REF, "revision": REVISION, "actions_url": ACTIONS_URL,
        "run_attempt": RUN_ATTEMPT, "deployed_at": TIMESTAMP,
    }
    return [
        {name: entry[name] for name in fields}
        for entry in history[:HISTORY_LIMIT]
        if isinstance(entry, dict)
        and all(_validated(entry.get(name), pattern) for name, pattern in fields.items())
    ]


def environment_status(*, password_configured: bool, history_path: Path = HISTORY_PATH) -> dict:
    environment, release = _current_release()
    history = []
    if environment != "local":
        try:
            history = _read_history(history_path)
        except (OSError, ValueError):
            pass
    current = next(
        (entry for entry in history if all(entry[name] == value for name, value in release.items())),
        None,
    )
    return {
        "environment": environment,
        "ref": release["ref"],
        "revision": release["revision"],
        "deployed_at": current["deployed_at"] if current else None,
        "actions_url": release["actions_url"],
        "password_configured": password_configured,
        "deployments": [
            {name: value for name, value in entry.items() if name != "run_attempt"}
            for entry in history
        ] if environment == "development" else [],
    }


def record_deployment(path: Path = HISTORY_PATH) -> None:
    """Записывается workflow под общей блокировкой после успешного запуска."""
    environment, release = _current_release()
    if environment == "local" or not all(release.values()):
        raise ValueError("Не заданы метаданные деплоя.")
    history = _read_history(path)
    if any(all(entry[name] == value for name, value in release.items()) for entry in history):
        return
    entry = release | {"deployed_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as temp:
        draft = Path(temp.name)
    try:
        draft.write_text(json.dumps([entry, *history[:HISTORY_LIMIT - 1]]) + "\n", encoding="utf-8")
        draft.replace(path)
    finally:
        draft.unlink(missing_ok=True)


if __name__ == "__main__":
    record_deployment()
