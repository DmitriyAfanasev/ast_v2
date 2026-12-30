import logging
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from app.core.config import Settings
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.ports import OfferAdapters
from app.offers.selection.eligibility import listing_rejections
from app.providers.base import matches as provider_matches
from app.providers.model_routes import catalog_search_path
from app.services.marketplace_search import search_marketplaces
from app.services.offer_workflow import prepare_offer
from support.offers import NO_MARKUP

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


async def test_alternative_zeekr_models_search_separately_and_accept_both() -> None:
    """Ищет 8X и 9X по отдельным маршрутам и допускает обе модели в итоговый подбор."""
    listings = {
        model: CarListing(
            source="auto_ru",
            external_id=model,
            brand="Zeekr",
            model=model,
            title=f"Zeekr {model}",
            price=8_000_000,
            currency="RUB",
            country="RU",
            year=2026,
        )
        for model in ("8X", "9X", "001")
    }
    routes: list[str | None] = []

    class Marketplace:
        """Возвращает объявления для запрошенного каталожного маршрута."""

        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            """Проверяет доступный маршрут и фильтрует карточку как адаптер площадки."""
            routes.append(catalog_search_path(filters, "auto_ru"))
            return [item for item in listings.values() if provider_matches(item, filters)]

    filters = CarSearchFilters(brand="Zeekr", model="8X или 9X", year_from=2026)
    results = await search_marketplaces(
        ["auto_ru"],
        filters,
        None,
        provider_factory=lambda _: Marketplace(),
    )
    assert routes == ["zeekr/8x", "zeekr/9x"]
    assert {item.model for item in results["auto_ru"][1]} == {"8X", "9X"}
    assert all(not list(listing_rejections(listings[model], filters)) for model in ("8X", "9X"))
    assert "model" in listing_rejections(listings["001"], filters)


@pytest.mark.parametrize(("model", "modification"), [("RX350", None), ("RX", "350")])
async def test_lexus_variant_reaches_each_marketplace(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    modification: str | None,
) -> None:
    """Сохраняет индекс Lexus из заявки при выборе выдачи на обеих площадках."""
    auto_ru = AsyncMock()
    drom = AsyncMock()
    providers = {"auto_ru": auto_ru, "drom": drom}
    for provider in providers.values():
        provider.search.return_value = []
    filters = CarSearchFilters(brand="Lexus", model=model, modification=modification)
    await search_marketplaces(
        list(providers),
        filters,
        None,
        provider_factory=providers.__getitem__,
    )

    auto_filters = auto_ru.search.await_args.args[0]
    drom_filters = drom.search.await_args.args[0]
    assert catalog_search_path(auto_filters, "auto_ru") == "lexus/rx-350"
    assert catalog_search_path(drom_filters, "drom") == "lexus/rx350"
    drom.search.assert_awaited_once()


@pytest.mark.asyncio
async def test_mercedes_g63_amg_variant_reaches_marketplaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Передаёт AMG-модификацию G-Class и выбирает AMG-раздел Auto.ru."""
    auto_ru = AsyncMock()
    drom = AsyncMock()
    providers = {"auto_ru": auto_ru, "drom": drom}
    for provider in providers.values():
        provider.search.return_value = []
    filters = CarSearchFilters(brand="Mercedes-Benz", model="G", modification="G 63 AMG")
    await search_marketplaces(
        list(providers),
        filters,
        None,
        provider_factory=providers.__getitem__,
    )

    auto_filters = auto_ru.search.await_args.args[0]
    drom_filters = drom.search.await_args.args[0]
    assert auto_filters.modification == "G 63 AMG"
    assert catalog_search_path(auto_filters, "auto_ru") == "mercedes/g_klasse_amg"
    assert catalog_search_path(drom_filters, "drom") == "mercedes-benz/g-class"


@pytest.mark.parametrize(
    ("enabled", "expected"),
    [
        ("encar,auto.ru,auto_ru,drom,mobile_de", ["auto_ru", "drom"]),
        ("drom,auto_ru,codex,avito,avito", ["drom", "auto_ru", "codex", "avito"]),
    ],
)
async def test_offer_search_uses_only_configured_russian_providers(
    adapters: OfferAdapters,
    caplog: pytest.LogCaptureFixture,
    enabled: str,
    expected: list[str],
) -> None:
    """Передаёт город и обе границы года только выбранным площадкам без дублей."""
    caplog.set_level(logging.WARNING)
    filters = CarSearchFilters(
        brand="Porsche",
        model="Panamera",
        city="Москва или Самара",
        year_from=2026,
        year_to=2027,
        vehicle_condition="used",
    )
    providers = {name: AsyncMock() for name in expected}
    for provider in providers.values():
        provider.search.return_value = []
    calls: list[str] = []

    def provider_for(name: str) -> AsyncMock:
        """Записывает выбор площадки, включая обращения к отключённым источникам."""
        calls.append(name)
        return providers[name]

    extract = AsyncMock(return_value=filters)
    adapters.extract = extract
    adapters.provider = provider_for
    result = await prepare_offer(
        "Porsche Panamera, 2026–2027, Москва или Самара",
        Settings(enabled_providers=enabled),
        Decimal("0.22"),
        NO_MARKUP,
        adapters=adapters,
    )

    assert result is None
    assert calls == expected * 4
    if "encar" in enabled:
        assert (
            "Unsupported offer providers in configuration: ['encar', 'mobile_de']" in caplog.text
        )
    for name, provider in providers.items():
        queries = [call.args[0] for call in provider.search.await_args_list]
        assert all(query.countries == ["RU"] for query in queries), name
        assert [query.city for query in queries] == ["Москва или Самара"] * 2 + [None] * 2, name
        assert all(query.vehicle_condition is None for query in queries), name
        assert all(query.search_max_mileage_km == 10_000 for query in queries), name
        assert [(query.year_from, query.year_to) for query in queries] == [
            (2026, 2027),
            (2024, 2025),
        ] * 2, name
