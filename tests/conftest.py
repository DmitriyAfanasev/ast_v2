from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from app.api.main import app
from app.domain.schemas import CarSearchFilters
from dishka import Provider, Scope, make_async_container
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture
def single_mail_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """Изолирует тесты очереди с подменённым подбором от вызова модели разбора."""
    filters = CarSearchFilters(brand="Audi", model="Q7")
    monkeypatch.setattr("app.offers.scenarios.extract_requests.ExtractVehicleRequests.many", AsyncMock(return_value=[filters]))


@pytest.fixture
def offline_engine_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Изолирует сценарии обработки писем от веб-поиска заводских характеристик."""
    monkeypatch.setattr("app.services.offer_workflow.lookup_engine", AsyncMock(return_value=None))


@pytest_asyncio.fixture
async def dishka_overrides(monkeypatch):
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
