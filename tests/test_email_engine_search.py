"""Проверки справочных ограничений от входящего письма до адресов площадок."""

import json
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from app.core.config import Settings
from app.domain.catalog_engine import CatalogEngine
from app.domain.schemas import CarListing, CarSearchFilters
from app.llm.engine_lookup import lookup_engine
from app.providers.auto_ru import search_query
from app.providers.codex_search import _search_pages
from app.providers.drom import append_search_filters
from app.providers.search_variants import engine_query, search_with_engine
from app.services import leasing_workflow as workflow
from app.services.leasing_selection import score_listing
from app.services.offer_diagnostics import OfferDiagnostics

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
    monkeypatch.setattr(workflow, "leasing_client", clients)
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
    search = workflow._marketplace_filters(filters)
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
