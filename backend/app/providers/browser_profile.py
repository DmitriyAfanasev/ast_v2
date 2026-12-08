"""Межпроцессная блокировка сохраняемого профиля браузера."""

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from app.providers.base import ProviderUnavailable


@asynccontextmanager
async def lock_browser_profile(
    profile_path: str,
    *,
    timeout_seconds: float = 90,
) -> AsyncIterator[None]:
    """Исключительно занимает профиль; при завершении или отмене освобождает блокировку.

    Ожидание ограничено timeout_seconds секундами. SQLite снимает блокировку
    при аварийном завершении процесса; файлы профиля при этом не удаляются.
    """
    directory = Path(profile_path)
    directory.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(directory.parent / (directory.name + ".lock.sqlite")), timeout=0)
    acquired = False
    try:
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while True:
            try:
                connection.execute("BEGIN EXCLUSIVE")
                acquired = True
                break
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorcode", None) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                if asyncio.get_running_loop().time() >= deadline:
                    raise ProviderUnavailable("Профиль браузера Auto.ru занят") from exc
                await asyncio.sleep(0.25)
        yield
    finally:
        if acquired:
            connection.rollback()
        connection.close()
