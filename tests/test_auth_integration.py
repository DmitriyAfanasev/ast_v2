"""Uses only an explicitly supplied, disposable PostgreSQL database."""

import os
from uuid import uuid4

import asyncpg
import pytest
from app.core.security import session_hash
from app.infra.auth import AuthStore
from app.infra.database import create_engine
from app.infra.postgres import PostgresQuotes
from sqlalchemy.ext.asyncio import async_sessionmaker


@pytest.mark.asyncio
async def test_auth_storage_and_quote_ownership():
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    pool = await asyncpg.create_pool(url)
    engine = create_engine(url)
    session = async_sessionmaker(engine, expire_on_commit=False)()
    try:
        repo = PostgresQuotes(session)
        auth = AuthStore(session)
        email = f"{uuid4()}@example.com"
        user = await auth.create_user(email.upper(), "correct-password")
        assert await auth.authenticate(email, "wrong") is None
        assert (await auth.authenticate(email.upper(), "correct-password"))["id"] == user["id"]
        session = await auth.create_session(user["id"])
        assert (await auth.get_user(session))["id"] == user["id"]
        assert (await auth.get_user(session))["permissions"] == []
        await auth.set_role(email, "admin", True)
        assert "mail.history.read" in (await auth.get_user(session))["permissions"]
        await auth.set_role(email, "admin", False)
        assert (await auth.get_user(session))["permissions"] == []
        async with pool.acquire() as c:
            assert await c.fetchval(
                "SELECT session_hash FROM auth_sessions WHERE user_id=$1", user["id"]
            ) == session_hash(session)
        quote = await repo.create("https://example.com", "drom", user["id"])
        assert await repo.owned_by(quote.id, user["id"])
        assert not await repo.owned_by(quote.id, uuid4())
        rotated = await auth.create_session(user["id"], session)
        assert await auth.get_user(session) is None
        assert await auth.get_user(rotated)
        await auth.delete_session(rotated)
        assert await auth.get_user(rotated) is None
        for _ in range(5):
            assert await auth.authenticate(email, "wrong") is None
        assert await auth.authenticate(email, "correct-password") is None
    finally:
        await session.close()
        await engine.dispose()
        await pool.close()
