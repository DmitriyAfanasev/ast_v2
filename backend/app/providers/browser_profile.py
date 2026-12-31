"""Межпроцессная блокировка сохраняемого профиля браузера."""

import asyncio
import logging
import re
import socket
import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from pathlib import Path

from app.providers.base import ProviderUnavailable

log = logging.getLogger(__name__)
_WORKER_PROFILE = Path("/data/browser-profiles/auto-ru")
_AVITO_PROFILE = Path("/data/browser-profiles/avito")
_AVITO_MAIL_PROFILE = Path("/data/browser-profiles/avito-mail")


_detail_timer: ContextVar[asyncio.Timeout | None] = ContextVar("detail_timer", default=None)


@asynccontextmanager
async def detail_timeout(seconds: float) -> AsyncIterator[None]:
    """Ограничивает чтение карточки без времени ожидания занятого профиля.

    :param seconds: Длительность в секундах.
    :yields: Управление на время действия контекста.
    """
    async with asyncio.timeout(seconds) as timer:
        token = _detail_timer.set(timer)
        started = asyncio.get_running_loop().time()
        try:
            yield
        finally:
            _detail_timer.reset(token)
            elapsed = asyncio.get_running_loop().time() - started
            deadline = timer.when()
            wait = max(0.0, deadline - started - seconds) if deadline is not None else 0
            log.info("Карточка profile_wait_seconds=%.3f work_seconds=%.3f", wait, elapsed - wait)


@contextmanager
def _profile_wait() -> Iterator[None]:
    """Приостанавливает только локальный таймер, оставляя в силе отмену и срок письма.

    :yields: Управление до выхода из контекста.
    """
    timer = _detail_timer.get()
    deadline = timer.when() if timer else None
    if timer is None or deadline is None or timer.expired():
        yield
        return
    loop = asyncio.get_running_loop()
    started = loop.time()
    timer.reschedule(None)
    try:
        yield
    finally:
        timer.reschedule(deadline + loop.time() - started)


@asynccontextmanager
async def profile_slot(lock: asyncio.Lock) -> AsyncIterator[None]:
    """Отделяет очередь карточек Авито, сохраняя срок остальных операций вызывающей стороны.

    :param lock: Блокировка совместного доступа.
    :yields: Управление на время действия контекста.
    """
    if _detail_timer.get() is None:
        async with lock:
            yield
        return
    with _profile_wait():
        async with asyncio.timeout(90):
            await lock.acquire()
    try:
        yield
    finally:
        lock.release()


def _recover_worker_profile(directory: Path) -> None:
    """Снимает оставшуюся после смены контейнера блокировку под общим замком воркеров.

    Только штатный том Compose принадлежит исключительно этим воркерам. Произвольный
    профиль, локальный процесс и неизвестные форматы блокировки оставляем Chromium.

    :param directory: Рабочий каталог.
    :raises ProviderUnavailable: Не удалось восстановить профиль браузера.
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

    :param profile_path: Путь к профилю браузера.
    :param timeout_seconds: Предельное время ожидания в секундах.
    :yields: Управление на время действия контекста.
    :raises ProviderUnavailable: Профиль браузера занят.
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
                    with _profile_wait():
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
