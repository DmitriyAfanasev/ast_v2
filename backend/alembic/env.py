"""Запускает миграции PostgreSQL с подключением приложения."""

import asyncio

from alembic import context
from app.core.config import RuntimeSettings
from app.infra.database import create_engine
from app.infra.models import Base
from sqlalchemy import func, select
from sqlalchemy.engine import Connection

config = context.config
target_metadata = Base.metadata


def run(connection: Connection) -> None:
    """Выполняет миграции на открытом подключении.

    :param connection: Соединение с сервисом.
    """
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async() -> None:
    """Выполняет миграции с блокировкой параллельного запуска."""
    engine = create_engine()
    try:
        async with engine.begin() as connection:
            await connection.execute(
                select(func.pg_advisory_xact_lock(func.hashtext("ast-quote-migrations")))
            )
            await connection.run_sync(run)
    finally:
        await engine.dispose()


if config.attributes.get("connection") is not None:
    run(config.attributes["connection"])
elif context.is_offline_mode():
    context.configure(
        url=RuntimeSettings().database_url,
        target_metadata=target_metadata,
        literal_binds=True,
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    asyncio.run(run_async())
