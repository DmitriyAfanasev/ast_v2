"""Async SQLAlchemy engine shared by identity and access control."""

from sqlalchemy.ext.asyncio import create_async_engine

from app.infra.runtime import database_url


def create_engine(url: str | None = None):
    url = url or database_url()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://") :]
    return create_async_engine(url, pool_pre_ping=True)


def engine_from_pool(pool):
    """Use the existing asyncpg pool through SQLAlchemy without owning its lifecycle."""
    from sqlalchemy.pool import NullPool

    class BorrowedConnection:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        async def close(self):
            if self.connection is not None:
                connection, self.connection = self.connection, None
                await pool.release(connection)

    async def acquire():
        return BorrowedConnection(await pool.acquire())

    return create_async_engine("postgresql+asyncpg://", async_creator=acquire, poolclass=NullPool)
