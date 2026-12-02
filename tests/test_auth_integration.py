"""Uses only an explicitly supplied, disposable PostgreSQL database."""

import os
from uuid import uuid4

import asyncpg
import pytest
from app.auth.service import AuthStore, session_hash
from app.infra.postgres import PostgresQuotes


@pytest.mark.asyncio
async def test_auth_storage_and_quote_ownership():
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    pool = await asyncpg.create_pool(url)
    try:
        repo = PostgresQuotes(pool)
        await repo.migrate()
        await repo.migrate()
        auth = AuthStore(pool)
        user = await auth.create_user("USER@example.com", "correct-password")
        assert await auth.authenticate("user@example.com", "wrong") is None
        assert (await auth.authenticate("USER@example.com", "correct-password"))["id"] == user["id"]
        session = await auth.create_session(user["id"])
        assert (await auth.get_user(session))["id"] == user["id"]
        async with pool.acquire() as c:
            assert await c.fetchval("SELECT session_hash FROM auth_sessions") == session_hash(
                session
            )
        quote = await repo.create("https://example.com", "drom", user["id"])
        assert await repo.owned_by(quote.id, user["id"])
        assert not await repo.owned_by(quote.id, uuid4())
        rotated = await auth.create_session(user["id"], session)
        assert await auth.get_user(session) is None
        assert await auth.get_user(rotated)
        await auth.delete_session(rotated)
        assert await auth.get_user(rotated) is None
        for _ in range(5):
            assert await auth.authenticate("user@example.com", "wrong") is None
        assert await auth.authenticate("user@example.com", "correct-password") is None
    finally:
        await pool.close()
