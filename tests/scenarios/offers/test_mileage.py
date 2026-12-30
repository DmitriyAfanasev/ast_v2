from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from app.core.config import Settings
from app.domain.offer_calculation import VatStatus
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.ports import OfferAdapters
from app.services.offer_workflow import prepare_offer
from support.offers import NO_MARKUP

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "mileage", "eligible"),
    [
        (None, 0, True),
        (None, 1, True),
        (None, 10_001, False),
        (15_000, 10_001, False),
        (100, 16, True),
        (100, 101, False),
        (0, 1, False),
    ],
)
async def test_new_car_mileage_limit(
    adapters: OfferAdapters,
    requested: int | None,
    mileage: int,
    eligible: bool,
) -> None:
    """Проверяет лимит по умолчанию и явный лимит, когда площадка вернула лишнюю машину."""

    async def extract(text: str, client: object) -> CarSearchFilters:
        """Возвращает параметры запроса с проверяемым лимитом в километрах."""
        return CarSearchFilters(
            brand="Audi",
            model="A8",
            year_from=2025,
            vehicle_condition="new",
            max_mileage_km=requested,
        )

    listing = CarListing(
        source="auto_ru",
        external_id="1",
        brand="Audi",
        model="A8",
        price=100,
        currency="RUB",
        country="RU",
        year=2025,
        mileage_km=None if mileage == 10_000 else mileage,
        description_original="Пробег 10 000 км" if mileage == 10_000 else "",
        photos=["https://example.com/a.jpg"],
        equipment=["Климат-контроль"],
        extra={"vehicle_condition": "new"},
    )

    provider = AsyncMock()
    provider.search.return_value = [listing]
    provider.get_listing.return_value = listing
    if mileage == 10_000:
        # Пробег из текста должен допустить машину при расширении лимита.
        analyzed = listing.model_copy(update={"mileage_km": mileage})
        adapters.analyze = AsyncMock(return_value=(analyzed, VatStatus.UNKNOWN))

    async def review(urls: list[str], client: object) -> list[bytes]:
        """Возвращает проверенное фото без обращения к сети."""
        return [b"photo"]

    adapters.extract = extract
    adapters.provider = lambda name: provider
    adapters.review = review
    adapters.render = lambda *args: b"pdf"
    result = await prepare_offer(
        "текст",
        Settings(enabled_providers="auto_ru"),
        Decimal("0.22"),
        NO_MARKUP,
        adapters=adapters,
    )
    queries = [call.args[0] for call in provider.search.await_args_list]
    limit = min(10_000, requested) if requested is not None else 1_000
    assert queries[0].search_max_mileage_km == min(1_000, limit)
    assert all(query.search_max_mileage_km <= limit for query in queries)
    if mileage <= min(1_000, limit):
        assert len(queries) == 1
    else:
        assert queries[1].search_max_mileage_km == limit
        assert queries[1].search_recent_days == 30
    assert (result is not None) is eligible


@pytest.mark.asyncio
async def test_default_mileage_filters_and_refresh_selected_listing(
    adapters: OfferAdapters, monkeypatch
):
    calls = []

    async def extract(text, client):
        return CarSearchFilters(
            brand="Mazda",
            model="CX-5",
            engine_volume_cm3=2000,
            power_hp=155,
            fuel_type="petrol",
            transmission="automatic",
        )

    class Provider:
        async def search(self, filters):
            calls.append(("filters", filters))
            return [self.listing()]

        def listing(self):
            return CarListing(
                source="auto_ru",
                external_id="1",
                brand="Mazda",
                model="cx_5",
                price=100,
                currency="RUB",
                country="RU",
                year=datetime.now().year,
                mileage_km=5,
                engine_volume_cm3=2000,
                power_hp=155,
                fuel_type="petrol",
                transmission="automatic",
                photos=["https://example.com/photo.jpg"],
            )

        async def get_listing(self, listing_id):
            calls.append(("detail", listing_id))
            car = self.listing()
            if sum(kind == "detail" for kind, _ in calls) > 1:
                car.equipment = ["Климат-контроль"]
            return car

    async def review(urls, client):
        return [b"photo"]

    async def to_thread(fn, *args):
        return fn(*args)

    adapters.extract = extract
    adapters.provider = lambda name: Provider()
    adapters.review = review
    monkeypatch.setattr("app.services.offer_workflow.asyncio.to_thread", to_thread)
    adapters.render = lambda candidate, *args: ",".join(candidate.listing.equipment).encode()
    offer = await prepare_offer(
        "text",
        Settings(enabled_providers="auto_ru"),
        Decimal(0),
        NO_MARKUP,
        adapters=adapters,
    )
    assert offer is not None and offer.pdf.decode() == "Климат-контроль"
    filters = calls[0][1]
    assert filters.search_max_mileage_km == 1_000 and filters.year_from == datetime.now().year
    assert (
        filters.engine_volume_cm3,
        filters.power_hp,
        filters.fuel_type,
        filters.transmission,
    ) == (2000, 155, "petrol", "automatic")
    assert sum(kind == "detail" for kind, _ in calls) == 2
