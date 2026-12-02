import asyncio

from alembic import context
from app.infra.database import create_engine
from app.infra.models import Base
from app.infra.runtime import database_url
from sqlalchemy import func, select

config = context.config
target_metadata = Base.metadata


def run(connection):
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async():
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
        url=database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    asyncio.run(run_async())
