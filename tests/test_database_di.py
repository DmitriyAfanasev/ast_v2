import httpx
import pytest
from app.api.main import app
from app.infra.auth import AuthStore
from app.infra.container import ApplicationProvider
from app.infra.postgres import PostgresQuotes
from dishka import make_async_container
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine


@pytest.mark.asyncio
async def test_sessions_are_scoped_and_closed(monkeypatch):
    engine = create_async_engine("postgresql+asyncpg://user:pass@localhost/test")
    monkeypatch.setattr("app.infra.container.create_engine", lambda: engine)
    closed = []
    original_close = AsyncSession.close

    async def close(session):
        closed.append(session)
        await original_close(session)

    monkeypatch.setattr(AsyncSession, "close", close)
    container = make_async_container(ApplicationProvider())
    try:
        async with container() as request:
            first = await request.get(AsyncSession)
            assert await request.get(AsyncSession) is first
            assert (await request.get(AuthStore)).session is first
            assert (await request.get(PostgresQuotes)).session is first
            async with container() as other_request:
                second = await other_request.get(AsyncSession)
                assert second is not first
            assert closed == [second]
        assert closed == [second, first]
    finally:
        await container.close()


@pytest.mark.asyncio
async def test_health_uses_request_session(dishka_overrides):
    class Session:
        def __init__(self):
            self.executed = False
            self.closed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            self.closed = True

        async def execute(self, query):
            self.executed = True

    session = Session()
    dishka_overrides({}, sessions=lambda: session)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/health")).json() == {"status": "ok"}
    assert session.executed and session.closed


@pytest.mark.asyncio
async def test_repository_reuses_session_for_independent_transactions():
    from contextlib import asynccontextmanager
    from uuid import uuid4

    class Session:
        def __init__(self):
            self.started = 0
            self.finished = 0

        @asynccontextmanager
        async def begin(self):
            self.started += 1
            try:
                yield
            finally:
                self.finished += 1

        async def scalar(self, query):
            return 1

    session = Session()
    repo = PostgresQuotes(session=session)
    assert await repo.owned_by(uuid4(), uuid4())
    assert await repo.owned_by(uuid4(), uuid4())
    assert session.started == session.finished == 2
