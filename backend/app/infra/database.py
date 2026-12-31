"""Подключение SQLAlchemy к PostgreSQL."""

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import RuntimeSettings


def create_engine(url: str | None = None) -> AsyncEngine:
    """Создаёт движок PostgreSQL с asyncpg и проверкой соединений пула.

    :param url: Адрес ресурса.
    :returns: Движок с настройками подключения.
    """
    url = url or RuntimeSettings().database_url
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://") :]
    return create_async_engine(url, pool_pre_ping=True)
