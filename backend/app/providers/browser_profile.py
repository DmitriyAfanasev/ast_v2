"""Межпроцессная блокировка сохраняемого профиля браузера."""

import asyncio
import logging
import re
import socket
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from app.providers.base import ProviderUnavailable

log = logging.getLogger(__name__)
_WORKER_PROFILE = Path("/data/browser-profiles/auto-ru")
_AVITO_PROFILE = Path("/data/browser-profiles/avito")
_AVITO_MAIL_PROFILE = Path("/data/browser-profiles/avito-mail")


def _recover_worker_profile(directory: Path) -> None:
    """Снимает оставшуюся после смены контейнера блокировку под общим замком воркеров.

    Только штатный том Compose принадлежит исключительно этим воркерам. Произвольный
    профиль, локальный процесс и неизвестные форматы блокировки оставляем Chromium.
    """
    if directory not in {_WORKER_PROFILE, _AVITO_PROFILE, _AVITO_MAIL_PROFILE}:
        return
    if directory.resolve() != directory:
        return
    lock = directory / "SingletonLock"
    if not lock.is_symlink():
        return
    try:
        owner = re.fullmatch(r"([0-9a-f]{12})-[1-9]\d*", str(lock.readlink()))
        host = socket.gethostname()
        if not owner or owner[1] == host or not re.fullmatch(r"[0-9a-f]{12}", host):
            return
        lock.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ProviderUnavailable("Не удалось восстановить профиль браузера") from exc
    log.warning("Снята остаточная блокировка Chromium предыдущего контейнера")


@asynccontextmanager
async def lock_browser_profile(
    profile_path: str,
    *,
    timeout_seconds: float = 90,
) -> AsyncIterator[None]:
    """Исключительно занимает профиль; при завершении или отмене освобождает блокировку.

    Ожидание ограничено timeout_seconds секундами. SQLite снимает блокировку
    при аварийном завершении процесса. После захвата восстанавливает штатный профиль.
    """
    directory = Path(profile_path)
    directory.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(
        str(directory.parent / (directory.name + ".lock.sqlite")), timeout=0
    )
    acquired = False
    try:
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while True:
            try:
                connection.execute("BEGIN EXCLUSIVE")
                acquired = True
                break
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorcode", None) not in (
                    sqlite3.SQLITE_BUSY,
                    sqlite3.SQLITE_LOCKED,
                ):
                    raise
                if asyncio.get_running_loop().time() >= deadline:
                    raise ProviderUnavailable("Профиль браузера занят") from exc
                try:
                    await asyncio.sleep(0.25)
                except asyncio.CancelledError:
                    log.warning("Запрос отменён во время ожидания профиля")
                    raise
        _recover_worker_profile(directory)
        yield
    finally:
        if acquired:
            connection.rollback()
        connection.close()
