"""Application-scoped dependencies and their lifecycle."""

import os
from collections.abc import AsyncIterator

from dishka import Provider, Scope, provide
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.infra.auth import AuthStore
from app.infra.database import create_engine
from app.infra.files import LocalFiles
from app.infra.postgres import PostgresQuotes
from app.mail.store import MailStore


class ApplicationProvider(Provider):
    @provide(scope=Scope.APP)
    async def engine(self) -> AsyncIterator[AsyncEngine]:
        engine = create_engine()
        try:
            yield engine
        finally:
            await engine.dispose()

    @provide(scope=Scope.APP)
    def session_factory(self, engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
        return async_sessionmaker(bind=engine, expire_on_commit=False)

    @provide(scope=Scope.REQUEST)
    async def session(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    @provide(scope=Scope.REQUEST)
    def quotes(self, session: AsyncSession) -> PostgresQuotes:
        return PostgresQuotes(session=session)

    @provide(scope=Scope.REQUEST)
    def auth(self, session: AsyncSession) -> AuthStore:
        return AuthStore(session=session)

    @provide(scope=Scope.REQUEST)
    def mail(self, session: AsyncSession, settings: Settings) -> MailStore:
        return MailStore(session=session, mailbox=settings.mail_address)

    @provide(scope=Scope.APP)
    def settings(self) -> Settings:
        return get_settings()

    @provide(scope=Scope.APP)
    def files(self) -> LocalFiles:
        return LocalFiles(os.getenv("QUOTE_FILES_PATH", "/data/quotes"))
