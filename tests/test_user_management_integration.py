"""Проверки статистики пользователей и блокировки на выделенной PostgreSQL."""

import os
from uuid import uuid4

import pytest
from app.accounts.models import AccountProfile
from app.domain.errors import EntityNotFound
from app.infra.auth import AuthStore
from app.infra.database import create_engine
from app.infra.managed_accounts import PostgresManagedAccounts
from app.infra.models import QuoteRecord
from app.infra.postgres import PostgresQuotes
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker


async def test_statistics_and_blocking() -> None:
    """Проверяет границы месяца, изоляцию счётчиков, поиск, страницы и отзыв сессий."""
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    engine = create_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    prefix = uuid4().hex
    password = "correct-password"
    try:
        async with sessions() as session:
            auth = AuthStore(session)
            accounts = PostgresManagedAccounts(session)
            user = await auth.create_user(f"{prefix}_%@example.org", password)
            other = await auth.create_user(f"{prefix}other@example.org", password)
            await auth.save_profile(
                user["id"], AccountProfile(first_name=prefix, phone="+79991234567")
            )
            tokens = [await auth.create_session(user["id"]) for _ in range(2)]
            repo = PostgresQuotes(session)
            quotes = [
                await repo.create("https://example.org/car", "drom", user["id"]) for _ in range(4)
            ]
            await repo.create("https://example.org/car", "drom", other["id"])
            async with session.begin():
                # Границы месяца вычисляются в БД, включая смещение +04:00.
                start = text(
                    "timezone('Europe/Samara', date_trunc('month', timezone('Europe/Samara', statement_timestamp())))"
                )
                for quote, expression in zip(
                    quotes,
                    (
                        start,
                        text(f"({start}) - interval '1 microsecond'"),
                        text(f"({start}) + interval '1 month' - interval '1 microsecond'"),
                        text(f"({start}) + interval '1 month'"),
                    ),
                    strict=True,
                ):
                    record = await session.get(QuoteRecord, quote.id)
                    assert record is not None
                    await session.execute(
                        text(f"UPDATE quotes SET created_at = {expression} WHERE id = :id"),
                        {"id": quote.id},
                    )
            page = await accounts.list_accounts(f"{prefix}_%", 0, 20)
            assert page.total == 1
            entry = page.items[0]
            assert (entry.quotes_total, entry.quotes_month) == (4, 2)
            assert entry.profile.first_name == prefix
            assert entry.roles == ["user"]
            assert (await accounts.list_accounts(prefix, 0, 1)).total == 2
            assert len((await accounts.list_accounts(prefix, 1, 1)).items) == 1
            assert not (await accounts.list_accounts(prefix, 2, 1)).items
            await accounts.set_active(user["id"], False)
            await accounts.set_active(user["id"], False)
            assert not (await accounts.list_accounts(f"{prefix}_%", 0, 20)).items[0].active
            assert (await accounts.list_accounts(prefix, 0, 20, active=False)).total == 1
            assert (await accounts.list_accounts(prefix, 0, 20, active=True)).total == 1
            assert (await accounts.list_accounts(prefix, 0, 20, email_confirmed=False)).total == 0
            assert (await accounts.list_accounts(prefix, 0, 20, email_confirmed=True)).total == 2
            for token in tokens:
                assert await auth.get_user(token) is None
            assert await auth.sign_in(user["email"], password, None) is None
            await accounts.set_active(user["id"], True)
            for token in tokens:
                assert await auth.get_user(token) is None
            assert await auth.sign_in(user["email"], password, None) is not None
            with pytest.raises(EntityNotFound):
                await accounts.set_active(uuid4(), False)
    finally:
        await engine.dispose()
