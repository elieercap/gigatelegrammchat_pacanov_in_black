"""Управление дочерним процессом Telegram-бота."""

import asyncio
import logging
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from time import monotonic

logger = logging.getLogger(__name__)
STOPPED = ("stopped", "Процесс бота остановлен.", None)
RETRY_LIMIT = 30
STOP_TIMEOUT = 5
LOG_DRAIN_TIMEOUT = 1


class BotProcess:
    def __init__(self, directory: Path, log_line: Callable[[str], None]) -> None:
        self.directory = directory
        self._log_line = log_line
        self._lock = asyncio.Lock()
        self._shutdown = asyncio.Event()
        self._supervisor: asyncio.Task[None] | None = None
        self._status: tuple[str, str, int | None] = STOPPED

    async def restart(self, env: dict[str, str]) -> None:
        """Wait for the first spawn. Raise on failure while the supervisor schedules a retry."""
        async with self._lock:
            await self._stop()
            self._shutdown.clear()
            started: asyncio.Future[OSError | ValueError | None] = (
                asyncio.get_running_loop().create_future()
            )
            self._status = ("restarting", "Запускаю процесс бота.", None)
            self._supervisor = asyncio.create_task(self._supervise(env, started))
            error = await asyncio.shield(started)
            if error is not None:
                raise error

    async def stop(self) -> None:
        async with self._lock:
            await self._stop()

    def status(self) -> tuple[str, str, int | None]:
        return self._status

    async def _stop(self) -> None:
        if self._supervisor is not None:
            self._shutdown.set()
            await asyncio.shield(self._supervisor)
            self._supervisor = None

    async def _supervise(
        self,
        env: dict[str, str],
        started: asyncio.Future[OSError | ValueError | None],
    ) -> None:
        retry_delay = 1
        try:
            while not self._shutdown.is_set():
                try:
                    child = await asyncio.create_subprocess_exec(
                        sys.executable,
                        "-m",
                        "gigatelegrammchat_pacanov_in_black.bot",
                        cwd=self.directory,
                        env=env | {"PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"},
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        start_new_session=True,
                    )
                except (OSError, ValueError) as error:
                    logger.exception("Не удалось запустить процесс бота")
                    if not started.done():
                        started.set_result(error)
                    message = "Не удалось запустить процесс бота."
                else:
                    started_at = monotonic()
                    self._status = ("running", "Процесс бота запущен.", child.pid)
                    logger.info("Запущен процесс Telegram-бота (PID %s)", child.pid)
                    if not started.done():
                        started.set_result(None)
                    code = await self._wait_for_child(child)
                    if self._shutdown.is_set():
                        return
                    message = f"Процесс бота завершился с кодом {code}."
                    logger.warning("%s", message)
                    if monotonic() - started_at >= RETRY_LIMIT:
                        retry_delay = 1
                self._status = (
                    "restarting",
                    f"{message} Повторный запуск через {retry_delay} с.",
                    None,
                )
                try:
                    await asyncio.wait_for(self._shutdown.wait(), timeout=retry_delay)
                except TimeoutError:
                    retry_delay = min(retry_delay * 2, RETRY_LIMIT)
        finally:
            if not started.done():
                started.cancel()
            self._status = STOPPED

    async def _wait_for_child(self, child: asyncio.subprocess.Process) -> int:
        assert child.stdout is not None
        reader = asyncio.create_task(self._read_logs(child.stdout))
        exited = asyncio.create_task(child.wait())
        stopping = asyncio.create_task(self._shutdown.wait())
        try:
            await asyncio.wait((exited, stopping), return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopping.cancel()
            if child.returncode is None:
                with suppress(ProcessLookupError):
                    child.terminate()
                if exited.cancelled():
                    exited = asyncio.create_task(child.wait())
                try:
                    await asyncio.wait_for(asyncio.shield(exited), timeout=STOP_TIMEOUT)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        child.kill()
                    await exited
            _, pending = await asyncio.wait((reader,), timeout=LOG_DRAIN_TIMEOUT)
            if pending:
                reader.cancel()
            await asyncio.gather(stopping, reader, return_exceptions=True)
        return exited.result()

    async def _read_logs(self, stream: asyncio.StreamReader) -> None:
        while True:
            try:
                line = await stream.readline()
            except ValueError:
                # StreamReader уже отбросил данные, превысившие его лимит.
                continue
            if not line:
                return
            text = line.decode("utf-8", errors="replace").rstrip("\r\n")
            with suppress(OSError, ValueError):
                print(text, flush=True)
            self._log_line(text)
