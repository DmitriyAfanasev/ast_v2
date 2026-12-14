from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from dishka import Provider, Scope, make_async_container


@pytest.fixture
def offline_engine_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Изолирует сценарии обработки писем от веб-поиска заводских характеристик."""
    monkeypatch.setattr("app.services.leasing_workflow.lookup_engine", AsyncMock(return_value=None))


@pytest_asyncio.fixture
async def dishka_overrides(monkeypatch):
    from app.api.main import app

    containers = []

    def make_factory(captured):
        def get_value():
            return captured

        return get_value

    def configure(values, *, sessions=None):
        provider = Provider()
        for dependency_type, value in values.items():
            provider.provide(make_factory(value), provides=dependency_type, scope=Scope.APP)
        if sessions is not None:
            from sqlalchemy.ext.asyncio import AsyncSession

            async def session():
                async with sessions() as db:
                    yield db

            provider.provide(session, provides=AsyncSession, scope=Scope.REQUEST)
        container = make_async_container(provider)
        containers.append(container)
        monkeypatch.setitem(app.state._state, "dishka_container", container)

    yield configure
    for container in containers:
        await container.close()
