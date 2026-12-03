"""Проверяет историю только на выделенной тестовой базе PostgreSQL."""

import os
from uuid import uuid4

import asyncpg
import pytest
from app.infra.auth import AuthStore
from app.infra.database import create_engine
from app.infra.postgres import PostgresQuotes
from app.quotes.models import VehicleInfo
from sqlalchemy.ext.asyncio import async_sessionmaker


@pytest.mark.asyncio
async def test_history_is_private_and_cursor_handles_identical_timestamps():
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    pool = await asyncpg.create_pool(url)
    engine = create_engine(url)
    session = async_sessionmaker(engine, expire_on_commit=False)()
    try:
        repo = PostgresQuotes(session)
        auth = AuthStore(session)
        first = await auth.create_user(f"{uuid4()}@example.test", "test-password-123")
        second = await auth.create_user(f"{uuid4()}@example.test", "test-password-123")
        own = [
            await repo.create(f"https://example.test/{n}", "drom", first["id"]) for n in range(3)
        ]
        other = await repo.create("https://example.test/private", "drom", second["id"])
        unowned = await repo.create("https://example.test/legacy", "drom")
        await repo.begin(own[0].id, 1)
        await repo.complete(own[0].id, 1, "example.pdf", VehicleInfo("Mitsubishi", "L200", 2026))
        # A stale attempt must not replace the vehicle attached to the completed PDF.
        await repo.complete(own[0].id, 2, "stale.pdf", VehicleInfo("Wrong", "Car", 2000))
        saved = await repo.get(own[0].id)
        assert (saved.vehicle_make, saved.vehicle_model, saved.vehicle_year) == (
            "Mitsubishi", "L200", 2026
        )
        async with pool.acquire() as connection:
            await connection.execute(
                "UPDATE quotes SET created_at='2026-01-01T10:00:00Z' WHERE id = ANY($1::uuid[])",
                [q.id for q in own],
            )
        expected = sorted((q.id for q in own), reverse=True)
        first_page = await repo.list_for_user(first["id"], 2)
        assert [q.id for q in first_page] == expected[:2]
        second_page = await repo.list_for_user(first["id"], 2, first_page[-1].id)
        assert [q.id for q in second_page] == expected[2:]
        assert all(q.id not in {other.id, unowned.id} for q in first_page + second_page)
        from_history = next(q for q in first_page + second_page if q.id == own[0].id)
        assert (from_history.vehicle_make, from_history.vehicle_model, from_history.vehicle_year) == (
            "Mitsubishi", "L200", 2026
        )
        assert await repo.list_for_user(first["id"], 2, other.id) == []
        assert await repo.list_for_user(first["id"], 2, uuid4()) == []
    finally:
        await session.close()
        await engine.dispose()
        await pool.close()
