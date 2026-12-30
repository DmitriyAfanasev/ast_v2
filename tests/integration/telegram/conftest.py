import os
from collections.abc import AsyncIterator

import pytest
from app.infra.database import create_engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@pytest.fixture
async def sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Изолирует заявки и очередь каждого теста во внешней транзакции PostgreSQL."""
    url = os.getenv("TEST_MAIL_DATABASE_URL")
    if not url:
        pytest.skip("Нужен выделенный PostgreSQL с применёнными миграциями")
    engine = create_engine(url)
    try:
        async with engine.connect() as connection:
            await connection.begin()
            yield async_sessionmaker(
                connection,
                join_transaction_mode="create_savepoint",
                expire_on_commit=False,
            )
    finally:
        await engine.dispose()
