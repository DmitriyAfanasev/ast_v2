"""Application-scoped dependencies and their lifecycle."""

import os
from collections.abc import AsyncIterator

import asyncpg
from dishka import Provider, Scope, provide
from sqlalchemy.ext.asyncio import AsyncEngine

from app.infra.auth import AuthStore
from app.infra.database import create_engine
from app.infra.files import LocalFiles
from app.infra.postgres import PostgresQuotes
from app.infra.runtime import pool


class ApplicationProvider(Provider):
    @provide(scope=Scope.APP)
    async def database(self) -> AsyncIterator[asyncpg.Pool]:
        db = await pool()
        try:
            yield db
        finally:
            await db.close()

    @provide(scope=Scope.APP)
    async def engine(self) -> AsyncIterator[AsyncEngine]:
        engine = create_engine()
        try:
            yield engine
        finally:
            await engine.dispose()

    @provide(scope=Scope.APP)
    def quotes(self, db: asyncpg.Pool) -> PostgresQuotes:
        return PostgresQuotes(db)

    @provide(scope=Scope.APP)
    def auth(self, repo: PostgresQuotes, engine: AsyncEngine) -> AuthStore:
        return AuthStore(repo.pool, engine)

    @provide(scope=Scope.APP)
    def files(self) -> LocalFiles:
        return LocalFiles(os.getenv("QUOTE_FILES_PATH", "/data/quotes"))
