from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from app.core.config import Settings
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.contracts import PreparedOffer
from app.offers.diagnostics.report import OfferDiagnostics
from app.offers.ports import OfferAdapters
from app.services.offer_workflow import prepare_offer
from app.services.photo_review import ReviewedPhotos
from support.offers import NO_MARKUP

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


@pytest.mark.parametrize("location", ["local", "cached", "national"])
async def test_offer_expands_to_russia_after_local_search(
    adapters: OfferAdapters,
    monkeypatch: pytest.MonkeyPatch,
    location: str,
) -> None:
    """Выбирает местную машину или находит её по РФ среди прежних и новых карточек."""
    filters = CarSearchFilters(brand="Volkswagen", model="Tavendor", city="Челябинск")
    candidate = CarListing(
        source="auto_ru",
        external_id="candidate",
        source_url="https://example.com/candidate",
        brand="Volkswagen",
        model="Tavendor",
        city="Челябинск" if location == "local" else "Екатеринбург",
        price=5_000_000,
        year=2026,
        currency="RUB",
        country="RU",
        equipment=["Подогрев сидений"],
    )
    excluded = candidate.model_copy(
        update={
            "external_id": "excluded",
            "source_url": "https://example.com/excluded",
            "city": "Владивосток",
            "price": Decimal(3_000_000),
        },
    )
    others = [
        candidate.model_copy(
            update={
                "external_id": str(index),
                "city": "Казань",
                "price": Decimal(4_000_000),
                "source_url": f"https://example.com/{index}",
                "mileage_km": 50_000,
            },
        )
        for index in range(15)
    ]
    cards = {car.external_id: car for car in [candidate, excluded, *others]}
    cities: list[str | None] = []

    class Marketplace:
        """Имитирует выдачу с объявлениями из соседних городов."""

        async def search(self, query: CarSearchFilters) -> list[CarListing]:
            """Показывает подходящую машину только на одном из этапов."""
            cities.append(query.city)
            if query.city:
                if location == "cached":
                    return [candidate]
                return others if location == "national" else [*others, candidate]
            return [excluded, candidate] if location == "national" else [excluded]

        async def get_listing(self, external_id: str) -> CarListing:
            """Подтверждает актуальность карточки."""
            return cards[external_id]

    monkeypatch.setattr(
        "app.offers.scenarios.extract_requests.ExtractVehicleRequests.filters",
        AsyncMock(return_value=filters),
    )
    adapters.review = AsyncMock(return_value=ReviewedPhotos([b"cover"]))
    adapters.render = lambda *args: b"offer"
    offer = await prepare_offer(
        "Volkswagen Tavendor в Челябинске",
        Settings(enabled_providers="auto_ru"),
        Decimal(0),
        NO_MARKUP,
        provider_factory=lambda _: Marketplace(),
        adapters=adapters,
    )
    assert offer is not None and offer.listing_url == candidate.source_url
    assert cities[0] == "Челябинск"
    assert (None in cities) == (location != "local")


async def test_offer_checks_next_model_year_candidates(
    adapters: OfferAdapters,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Доходит до шестой карточки G8 и указывает причину отсева предыдущего поколения."""
    candidate = CarListing(
        source="auto_ru",
        external_id="1161195737-1b016d17",
        brand="Audi",
        model="Q7",
        title="Audi Q7 III (G8)",
        year=None,
        price=18990000,
        currency="RUB",
        country="RU",
        fuel_type="diesel",
        equipment=["Подогрев сидений"],
        source_url="https://auto.ru/cars/new/group/audi/q7/25061067/25067721/1161195737-1b016d17/",
        extra={"engine_volume_display": "3,0 л", "vehicle_condition": "new"},
    )
    listings = [
        candidate.model_copy(
            update={
                "external_id": str(index),
                "year": 2026,
                "price": Decimal(18600000 + index),
                "equipment": [],
                "source_url": None,
            }
        )
        for index in range(5)
    ]
    previous = listings[0].model_copy(
        update={"external_id": "previous", "title": "Audi Q7 II (4M)", "price": Decimal(13980000)}
    )
    listings.extend([previous, candidate])

    class Provider:
        """Возвращает объявления с обоими поколениями и разной полнотой данных."""

        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            """Проверяет модельный год на границе поиска."""
            assert filters.model_year == 2027 and filters.year_from is None
            return listings

        async def get_listing(self, listing_id: str) -> CarListing:
            """Возвращает полную карточку по идентификатору."""
            return next(item for item in listings if item.external_id == listing_id)

    extract = AsyncMock(
        return_value=CarSearchFilters(
            brand="Audi",
            model="Q7",
            model_year=2027,
            nominal_engine_volume_cm3=3000,
            fuel_type="diesel или petrol",
            vehicle_condition="new",
        )
    )
    adapters.extract = extract
    adapters.provider = lambda name: Provider()
    render = AsyncMock(return_value=PreparedOffer(pdf=b"offer", listing_url=candidate.source_url))
    monkeypatch.setattr("app.services.offer_workflow._render_candidate", render)
    diagnostics = OfferDiagnostics()
    result = await prepare_offer(
        "Audi Q7, 2027 модельный год, 3,0 л",
        Settings(enabled_providers="auto_ru"),
        Decimal("0.22"),
        NO_MARKUP,
        diagnostics=diagnostics,
        adapters=adapters,
    )
    assert result is not None and result.listing_url == candidate.source_url
    assert render.await_args.args[0].listing.external_id == candidate.external_id
    assert "Audi Q7 II (4M)" in diagnostics.summary()
    assert (
        "не подтверждены запрошенный модельный год или соответствующее поколение"
        in diagnostics.summary()
    )
    assert diagnostics.summary().count("Нет подтверждённых сведений об оснащении для КП.") == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("year_from,year_to", [(None, None), (2021, None), (None, 2022)])
async def test_default_year_applies_only_when_no_year_requested(
    adapters: OfferAdapters, year_from, year_to
):
    seen = []

    async def extract(text, client):
        return CarSearchFilters(brand="Audi", model="A8", year_from=year_from, year_to=year_to)

    class Provider:
        async def search(self, filters):
            seen.append(filters)
            return []

    adapters.extract = extract
    adapters.provider = lambda name: Provider()
    diagnostics = OfferDiagnostics()
    result = await prepare_offer(
        "текст",
        Settings(enabled_providers="auto_ru"),
        Decimal("0.22"),
        NO_MARKUP,
        diagnostics=diagnostics,
        adapters=adapters,
    )
    assert result is None
    assert seen[0].year_from == (
        datetime.now().year if year_from is None and year_to is None else year_from
    )
    assert seen[0].year_to == year_to
    assert seen[0].search_recent_days == 30
    assert seen[0].search_max_mileage_km == 1_000
    assert seen[0].vehicle_condition is None
    assert seen[0].city is None
    assert seen[0].search_no_damage is True
    assert seen[0].search_in_stock is True
    summary = diagnostics.summary()
    assert "Поиск по запросу «Audi A8»" in summary
    assert "Раздел площадок — «Все»" in summary
    assert "География — все регионы России" in summary
    if year_to is None:
        assert f"Год выпуска — от {year_from or datetime.now().year}" in summary
    else:
        assert f"Год выпуска — до {year_to}" in summary
    assert "Пробег — до 1 000 км" in summary
    assert "Пробег — до 10 000 км" in summary
    assert "Период публикации — последние 30 дн." in summary
    assert "Наличие — в наличии, непроданные" in summary
    assert "Состояние — не битые" in summary
    assert summary.endswith("Подходящих вариантов не найдено.")
