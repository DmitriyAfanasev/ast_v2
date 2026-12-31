"""Общий интервал между загрузками страниц площадки у воркеров одного хоста."""

import asyncio
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Literal

from app.core.config import Settings
from app.providers.base import ProviderUnavailable

log = logging.getLogger(__name__)
type Marketplace = Literal["avito", "auto_ru", "drom"]


def _reserve(path: Path, source: Marketplace, interval: float) -> float:
    """Занимает текущий момент или возвращает ожидание в секундах без брони на будущее.

    :param path: Путь к ресурсу.
    :param source: Источник данных.
    :param interval: Интервал между операциями.
    :returns: Задержка до обращения в секундах.
    :raises ProviderUnavailable: Не удалось согласовать интервал запросов площадки.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=2)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS starts (source TEXT PRIMARY KEY, ts REAL)")
            row = db.execute("SELECT ts FROM starts WHERE source = ?", (source,)).fetchone()
            now = time.monotonic()
            # После перезагрузки хоста сохранённое значение может оказаться в будущем.
            if row and 0 <= now - row[0] < interval:
                return interval - (now - row[0])
            db.execute("INSERT OR REPLACE INTO starts VALUES (?, ?)", (source, now))
            return 0
    except (OSError, sqlite3.Error) as exc:
        raise ProviderUnavailable("Не удалось согласовать интервал запросов площадки") from exc


async def wait_for_marketplace(source: Marketplace, settings: Settings) -> None:
    """Разносит старты загрузок, освобождая SQLite до сна и повторной проверки.

    :param source: Источник данных.
    :param settings: Настройки приложения.
    """
    interval = settings.marketplace_interval_seconds
    if not interval:
        return
    path = settings.marketplace_spacing_db.expanduser()
    while delay := await asyncio.to_thread(_reserve, path, source, interval):
        log.debug(
            "Ожидание следующей загрузки площадки",
            extra={"event_fields": {"provider": source, "wait_ms": round(delay * 1000)}},
        )
        await asyncio.sleep(delay)
