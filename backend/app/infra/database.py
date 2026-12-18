"""Подключение SQLAlchemy к PostgreSQL."""


import asyncpg
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import RuntimeSettings


def create_engine(url: str | None = None) -> AsyncEngine:
    """Создаёт движок PostgreSQL с asyncpg и проверкой соединений пула."""
    url = url or RuntimeSettings().database_url
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://") :]
    return create_async_engine(url, pool_pre_ping=True)


async def create_pool() -> asyncpg.Pool:
    """Открывает пул PostgreSQL, который закрывает вызывающая сторона."""
    return await asyncpg.create_pool(RuntimeSettings().database_url, min_size=1, max_size=10)
