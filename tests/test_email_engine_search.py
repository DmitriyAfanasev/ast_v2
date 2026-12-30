"""Проверки справочных ограничений от входящего письма до адресов площадок."""

import json
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from app.core.config import Settings
from app.domain.catalog_engine import CatalogEngine, CatalogModelYear
from app.domain.schemas import CarListing, CarSearchFilters
from app.llm.engine_lookup import lookup_engine
from app.offers.cards.rules import rejection_reasons
from app.offers.search.attempts import offer_search_attempts
from app.providers.auto_ru import search_query
from app.providers.codex_search import _search_pages
from app.providers.drom import append_search_filters
from app.providers.search_variants import engine_query, search_with_engine
from app.services import offer_workflow as workflow
from app.services.marketplace_search import marketplace_filters
from app.services.offer_diagnostics import OfferDiagnostics
from app.services.offer_selection import score_listing

BMW_REQUEST = (
    "Добрый день! Коллеги, ищу новую BMW 7 серии 740d xDrive. "
    "Кузов и салон – черные. Максимальная комплектация. Просьба запросить КП у поставщиков."
)
BMW_ENGINE = CatalogEngine(
    sources=[
        "https://www.bmw.de/de/neufahrzeuge/7er/limousine/bmw-7er-limousine-technische-daten.html"
    ],
    power_hp=[286, 299, 313],
    displacement_cm3=2993,
    marketplace_fuels=["diesel", "hybrid"],
    drive="full",
)


@pytest.mark.parametrize("catalog_available", [True, False])
async def test_audi_model_year_and_nominal_displacement(
    monkeypatch: pytest.MonkeyPatch, catalog_available: bool
) -> None:
    """Проверяет исходное письмо от разбора до запроса площадок и отбора карточки."""
    extraction, catalog = AsyncMock(), AsyncMock()
    extraction.complete.return_value = json.dumps(
        {
            "brand": "Audi",
            "model": "Q7",
            "year_from": 2027,
            "engine_volume_cm3": 3000,
            "fuel_type": "diesel или petrol",
            "vehicle_condition": "new",
        }
    )
    catalog.complete_structured.return_value = CatalogEngine(
        sources=["https://www.audi-mediacenter.com/"] if catalog_available else [],
        power_hp=[245, 299],
        displacement_cm3=2967,
        marketplace_fuels=["diesel", "hybrid"],
        drive="full",
    ).model_dump_json()
    monkeypatch.setattr(workflow, "offer_client", Mock(side_effect=[extraction, catalog]))
    filters = await workflow._extract_filters(
        "Клиент ищет AUDI Q7 2027 модельный год, новый 3,0 л. "
        "Дизель или бензин, комплектация средняя и выше.",
        Settings(),
    )
    assert filters.model_year == 2027 and filters.year_from is filters.year_to is None
    identity = json.loads(catalog.complete_structured.await_args.args[0][1]["content"])
    assert identity["model_year"] == 2027 and identity["nominal_engine_volume_cm3"] == 3000
    assert "year_from" not in identity
    search = marketplace_filters(filters)
    auto, drom = map(urlsplit, _search_pages(search))
    assert auto.path == "/rossiya/cars/audi/q7/25061062/all/"
    assert drom.path == "/audi/q7/generation3/"
    aq, dq = parse_qs(auto.query), parse_qs(drom.query)
    assert "year_from" not in aq and "minyear" not in dq and "engine_group" not in aq
    assert (aq["displacement_from"], aq["displacement_to"]) == (["2950"], ["3049"])
    assert (dq["mv"], dq["xv"]) == (["2.95"], ["3.049"])
    assert "power_from" not in aq and "minpower" not in dq
    diagnostics = OfferDiagnostics()
    diagnostics.record_search(search)
    assert "Модельный год — 2027" in diagnostics.summary()
    assert "Поколение по каталогу — G8" in diagnostics.summary()
    assert "3,0 л (номинально)" in diagnostics.summary()
    assert "Топливо — дизель или бензин" in diagnostics.summary()
    listing = CarListing(
        source="auto_ru",
        external_id="101001",
        brand="Audi",
        model="Q7",
        title="Audi Q7",
        price=10000000,
        country="RU",
        currency="RUB",
        year=2026,
        mileage_km=0,
        engine_volume_cm3=2967,
        fuel_type="hybrid",
        description_original="Автомобиль 2027 модельного года",
        extra={"attributes": {"Тип двигателя": "дизельный гибрид"}},
    )
    assert score_listing(listing, filters) is not None
    assert score_listing(listing.model_copy(update={"fuel_type": "petrol"}), filters) is not None
    assert score_listing(listing.model_copy(update={"fuel_type": "electric"}), filters) is None
    wrong_year = listing.model_copy(update={"year": 2027, "description_original": ""})
    assert rejection_reasons(wrong_year, filters) == ["model_year"]
    generation = listing.model_copy(
        update={"title": "Audi Q7 III (G8), 2026", "description_original": ""}
    )
    assert score_listing(generation, filters) is not None
    assert score_listing(generation.model_copy(update={"year": None}), filters) is not None
    previous = generation.model_copy(update={"title": "Audi Q7 II (4M), 2026"})
    assert rejection_reasons(previous, filters) == ["model_year"]
    contradictory = generation.model_copy(update={"description_original": "Модельный год 2028"})
    assert rejection_reasons(contradictory, filters) == ["model_year"]
    wrong_volume = listing.model_copy(update={"engine_volume_cm3": 3500})
    assert rejection_reasons(wrong_volume, filters) == ["nominal_engine_volume_cm3"]


async def test_catalog_can_confirm_model_year_by_factory_generation() -> None:
    """Использует справочное поколение и без результата поиска параметров двигателя."""
    client = AsyncMock()
    client.complete_structured.return_value = CatalogEngine(
        sources=[],
        power_hp=[],
        displacement_cm3=None,
        marketplace_fuels=[],
        drive=None,
        model_year_generation=CatalogModelYear(
            year=2025,
            generation_labels=["XV80"],
            production_years=[2024],
            source="https://example.test/catalog",
        ),
    ).model_dump_json()
    filters = CarSearchFilters(brand="Toyota", model="Camry", model_year=2025)
    engine = await lookup_engine(filters, client)
    assert engine is not None
    listing = CarListing(
        source="drom",
        external_id="101001",
        brand="Toyota",
        model="Camry",
        title="Toyota Camry XV80",
        price=5000000,
        country="RU",
        currency="RUB",
        year=2024,
    )
    assert score_listing(listing, filters.with_catalog_engine(engine)) is not None
    assert score_listing(listing, filters) is None


async def test_email_resolves_catalog_once_before_marketplace_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сохраняет условия письма и учитывает обе записи мощности мягкого гибрида в выдаче."""
    extraction, catalog = AsyncMock(), AsyncMock()
    extraction.complete.return_value = json.dumps(
        {
            "brand": "BMW",
            "model": "7 серии",
            "modification": "740d xDrive",
            "color": "чёрный",
            "vehicle_condition": "new",
            "interior_colors": ["black"],
        }
    )
    catalog.complete_structured.return_value = BMW_ENGINE.model_dump_json()
    clients = Mock(side_effect=[extraction, catalog])
    monkeypatch.setattr(workflow, "offer_client", clients)
    filters = await workflow._extract_filters(BMW_REQUEST, Settings())
    assert filters.vehicle_condition == "new" and filters.trim_level == "maximum"
    assert filters.color == "black" and filters.interior_colors == ["black"]
    assert (
        filters.power_hp is None and filters.engine_volume_cm3 is None and filters.fuel_type is None
    )
    identity = json.loads(catalog.complete_structured.await_args.args[0][1]["content"])
    assert identity["modification"] == "740d xDrive" and identity["year_from"] == filters.year_from
    assert "search_request" not in identity
    assert clients.call_args.kwargs == {"web_search": True}
    search = marketplace_filters(filters)
    auto, drom = map(urlsplit, _search_pages(search))
    assert auto.path == "/rossiya/cars/bmw/all/" and drom.path == "/bmw/color-black/"
    aq, dq = parse_qs(auto.query), parse_qs(drom.query)
    assert (aq["power_from"], aq["power_to"]) == (["286"], ["313"])
    assert (dq["minpower"], dq["maxpower"]) == (["286"], ["313"])
    assert (dq["mv"], dq["xv"], dq["privod"]) == (["2.993"], ["3.0"], ["3"])
    assert (aq["displacement_from"], aq["displacement_to"]) == (["2993"], ["3000"])
    assert "engine_group" not in aq
    diagnostics = OfferDiagnostics()
    diagnostics.record_search(search)
    assert "286, 299, 313 л.с." in diagnostics.summary()
    car = CarListing(
        source="drom",
        external_id="101001",
        brand="BMW",
        model="7-Series",
        title="BMW 7-Series 740d xDrive",
        price=10000000,
        country="RU",
        currency="RUB",
        year=filters.year_from,
        color="black",
        power_hp=286,
    )
    assert score_listing(car, filters) is not None
    assert score_listing(car.model_copy(update={"title": "BMW 7-Series 740i"}), filters) is None


async def test_single_catalog_power_and_empty_search_fallback() -> None:
    """Ищет с одинаковыми границами мощности и снимает справочные параметры при пустой выдаче."""
    engine = BMW_ENGINE.model_copy(update={"power_hp": [557]})
    filters = CarSearchFilters(brand="Mercedes-Benz", model="Maybach GLS").with_catalog_engine(
        engine
    )
    search = AsyncMock(side_effect=[[], []])
    await search_with_engine(filters, search)
    primary, fallback = [call.args[0] for call in search.await_args_list]
    assert primary.brand == filters.brand and primary.model is None
    query = parse_qs(search_query(primary).lstrip("?"))
    assert query["power_from"] == query["power_to"] == ["557"]
    assert (
        fallback.model == filters.model
        and fallback.catalog_engine is None
        and fallback.drive is None
    )


async def test_explicit_engine_conditions_and_unknown_catalog() -> None:
    """Сохраняет явно заданные значения и допускает обычный поиск при ошибке каталога."""
    filters = CarSearchFilters(brand="BMW", model="7 серии", power_hp=250, engine_volume_cm3=2800)
    query = engine_query(filters.with_catalog_engine(BMW_ENGINE))
    path, _ = append_search_filters(query, "/bmw/", "/bmw/")
    params = parse_qs(urlsplit(path).query)
    assert params["minpower"] == ["250"] and "maxpower" not in params
    assert params["mv"] == ["2.8"] and "xv" not in params
    client = AsyncMock()
    client.complete_structured.return_value = BMW_ENGINE.model_copy(
        update={"sources": []}
    ).model_dump_json()
    assert await lookup_engine(filters, client) is None
    client.complete_structured.side_effect = TimeoutError()
    assert await lookup_engine(filters, client) is None


async def test_engine_search_filters_other_models_before_shortlisting() -> None:
    """Однотипный двигатель X5 и X6 не должен вытеснить X7 из проверки карточек."""
    filters = CarSearchFilters(brand="BMW", model="X7").with_catalog_engine(BMW_ENGINE)
    cars = [
        CarListing(
            source="auto_ru",
            external_id=model,
            brand="BMW",
            model=model,
            price=15_000_000,
            country="RU",
            currency="RUB",
        )
        for model in ("X5", "X6", "X7")
    ]
    assert await search_with_engine(filters, AsyncMock(return_value=cars)) == [cars[-1]]


@pytest.mark.usefixtures("offline_engine_catalog")
async def test_listing_reference_keeps_mileage_and_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    """Поиск по примеру допускает указанный пробег и сверяет 2.0 по объёму двигателя."""
    request = CarSearchFilters(
        brand="BMW",
        model="X1",
        modification="2.0",
        max_mileage_km=55_184,
        year_from=2024,
        year_to=2024,
    )
    monkeypatch.setattr(workflow, "extract_request", AsyncMock(return_value=request))
    filters = await workflow._extract_filters(
        "Ищем такой вариант https://www.avito.ru/moskva/avtomobili/bmw_x1_2.0_amt_2024_55_184_km_1",
        Settings(),
    )
    attempt = next(offer_search_attempts(filters))
    assert marketplace_filters(attempt).search_max_mileage_km == 55_184
    listing = CarListing(
        source="drom",
        external_id="1",
        brand="BMW",
        model="X1",
        year=2024,
        mileage_km=55_184,
        engine_volume_cm3=1998,
        price=5_195_000,
        country="RU",
        currency="RUB",
    )
    assert score_listing(listing, attempt) is not None
    assert score_listing(listing.model_copy(update={"mileage_km": 55_185}), attempt) is None
    assert score_listing(listing.model_copy(update={"engine_volume_cm3": 1499}), attempt) is None
