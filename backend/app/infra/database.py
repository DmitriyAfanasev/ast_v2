"""Подключение SQLAlchemy к PostgreSQL."""

from typing import Any

import asyncpg
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import RuntimeSettings


def create_engine(url: str | None = None) -> AsyncEngine:
    """Создаёт движок PostgreSQL с asyncpg и проверкой соединений пула."""
    url = url or RuntimeSettings().database_url
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://") :]
    return create_async_engine(url, pool_pre_ping=True)


def engine_from_pool(pool: asyncpg.Pool) -> AsyncEngine:
    """Использует существующий пул asyncpg через SQLAlchemy, не владея его жизненным циклом.

    Закрытие возвращённого движка не закрывает переданный пул.
    """

    class BorrowedConnection:
        """Оборачивает соединение asyncpg для возврата в пул."""

        def __init__(self, connection: asyncpg.Connection[Any]) -> None:
            """Запоминает заимствованное соединение."""
            self.connection: asyncpg.Connection[Any] | None = connection

        def __getattr__(self, name: str) -> Any:
            """Делегирует атрибуты исходному соединению."""
            connection = self.__dict__["connection"]
            if connection is None:
                raise AttributeError(name)
            return getattr(connection, name)

        async def close(self) -> None:
            """Возвращает соединение в пул ровно один раз."""
            if self.connection is not None:
                connection, self.connection = self.connection, None
                await pool.release(connection)

    async def acquire() -> BorrowedConnection:
        """Заимствует соединение из пула."""
        return BorrowedConnection(await pool.acquire())

    return create_async_engine("postgresql+asyncpg://", async_creator=acquire, poolclass=NullPool)


async def create_pool() -> asyncpg.Pool:
    """Открывает пул PostgreSQL, который закрывает вызывающая сторона."""
    return await asyncpg.create_pool(RuntimeSettings().database_url, min_size=1, max_size=10)
