from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from app.core.config import Settings
from app.domain.markup import Markup
from app.domain.offer_calculation import VatStatus
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.contracts import PreparedOffer
from app.offers.diagnostics.report import OfferDiagnostics
from app.offers.ports import OfferAdapters
from app.services.offer_workflow import prepare_offer
from support.offers import NO_MARKUP

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


async def test_model_year_compares_recent_drom_listing_with_auto_ru(
    adapters: OfferAdapters,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сравнивает площадки по итоговой цене и отбрасывает просроченную публикацию Дрома."""
    now = datetime.now(UTC)
    drom = CarListing(
        source="drom",
        external_id="764587868",
        brand="Audi",
        model="Q7",
        title="Audi Q7, 2026",
        year=2026,
        published_at=now - timedelta(days=4),
        mileage_km=10,
        price=17800000,
        currency="RUB",
        country="RU",
        fuel_type="hybrid",
        color="black",
        equipment=["Подогрев сидений"],
        extra={
            "engine_volume_display": "3,0 л",
            "attributes": {"Поколение": "3 поколение", "Двигатель": "дизель, гибрид"},
        },
    )
    old = drom.model_copy(
        update={
            "external_id": "173923306",
            "published_at": now - timedelta(days=21),
            "source_updated_at": now,
            "price": Decimal(17490000),
        }
    )
    expired = old.model_copy(
        update={
            "external_id": "173923307",
            "published_at": now - timedelta(days=31),
            "price": Decimal(17_000_000),
        },
    )
    auto = drom.model_copy(
        update={
            "source": "auto_ru",
            "external_id": "1161195737-1b016d17",
            "title": "Audi Q7 III (G8)",
            "price": Decimal(18690000),
        }
    )

    class Provider:
        """Возвращает объявления с обеих площадок."""

        def __init__(self, source: str) -> None:
            """Запоминает объявления выбранной площадки."""
            self.listings = [auto] if source == "auto_ru" else [expired, old, drom]

        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            """Возвращает выдачу по модельному году."""
            assert filters.search_recent_days == 30
            return self.listings

        async def get_listing(self, listing_id: str) -> CarListing:
            """Возвращает детальную карточку без модификации исходной даты."""
            return next(item for item in self.listings if item.external_id == listing_id)

    filters = CarSearchFilters(
        brand="Audi",
        model="Q7",
        model_year=2027,
        nominal_engine_volume_cm3=3000,
        fuel_type="diesel или petrol",
        vehicle_condition="new",
    )
    adapters.extract = AsyncMock(return_value=filters)
    adapters.provider = Provider
    render = AsyncMock(return_value=PreparedOffer(pdf=b"offer", listing_url=None))
    monkeypatch.setattr("app.services.offer_workflow._render_candidate", render)
    diagnostics = OfferDiagnostics()
    result = await prepare_offer(
        "Audi Q7, 2027 модельный год, 3,0 л",
        Settings(enabled_providers="auto_ru,drom"),
        Decimal("0.22"),
        Markup(),
        diagnostics=diagnostics,
        adapters=adapters,
    )
    assert result is not None
    assert render.await_args.args[0].listing.external_id == old.external_id
    assert render.await_args.args[1] == Decimal("21977934.00")
    assert "№ 173923307, 17 000 000 ₽ — Объявление опубликовано раньше" in diagnostics.summary()


async def test_model_year_in_description_after_first_batch(
    adapters: OfferAdapters, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Проверяет вторую партию и не подменяет модельный год календарным или индексом мотора."""
    filters = CarSearchFilters(
        brand="Mercedes-Benz",
        model="G-Class",
        year_from=2026,
        model_year=2027,
        modification="G 450d",
        restyling="any",
    )
    cars = [
        CarListing(
            source="auto_ru",
            external_id=str(index),
            source_url=f"https://example.com/{index}",
            brand="Mercedes-Benz",
            model="G-Class",
            title="Mercedes-Benz G-Класс 450 d III (W465) Рестайлинг",
            year=2026,
            price=23_000_000 + index,
            currency="RUB",
            country="RU",
            photos=["https://example.com/photo.jpg"],
            equipment=["Подогрев сидений"],
        )
        for index in range(17)
    ]
    details = {car.external_id: car for car in cars}
    winner = cars[-1].model_copy(
        update={"description_original": "Выпуск 2026, 2027 модельный год. Капот без петель."},
    )
    details["16"] = winner
    details["15"] = winner.model_copy(
        update={
            "external_id": "15",
            "source_url": cars[15].source_url,
            "title": "Mercedes-Benz G-Класс 400 d Рестайлинг",
        },
    )
    provider = AsyncMock()
    provider.search.return_value = cars
    provider.get_listing.side_effect = details.__getitem__
    monkeypatch.setattr(
        "app.offers.scenarios.extract_requests.ExtractVehicleRequests.filters",
        AsyncMock(return_value=filters),
    )
    adapters.analyze = AsyncMock(side_effect=lambda car, client: (car, VatStatus.UNKNOWN))
    adapters.review = AsyncMock(return_value=[b"photo"])
    adapters.render = lambda *args: b"pdf"
    offer = await prepare_offer(
        "G 450d 2027 модельный год",
        Settings(enabled_providers="auto_ru"),
        Decimal(0),
        NO_MARKUP,
        provider_factory=lambda name: provider,
        adapters=adapters,
    )
    assert offer == PreparedOffer(b"pdf", winner.source_url)
