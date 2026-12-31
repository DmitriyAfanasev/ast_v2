"""Проверки уточнения модели до запроса и после чтения карточек."""

import ast
import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from app.catalog.auto_ru_catalog import AUTO_RU_MODELS
from app.catalog.drom_catalog import DROM_MODELS
from app.catalog.model_identity import resolve_catalog_model
from app.core.config import Settings
from app.domain.catalog_engine import CatalogEngine
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.selection.ranking import score_listing
from app.parsers.drom import validate_listing_url
from app.providers.auto_ru import AutoRuProvider
from app.providers.drom import DromProvider
from app.providers.model_routes import Marketplace, catalog_search_path
from app.services import offer_workflow as workflow
from app.services.marketplace_search import search_marketplaces


def test_catalog_names_round_trip() -> None:
    """Каждая пара справочника доступна по полному имени, включая составные марки."""
    catalogs: dict[Marketplace, dict[tuple[str, str], str]] = {
        "auto_ru": AUTO_RU_MODELS,
        "drom": DROM_MODELS,
    }
    for provider, catalog in catalogs.items():
        for (brand, model), path in catalog.items():
            filters = CarSearchFilters(brand=f"{brand} {model}")
            assert catalog_search_path(filters, provider) == path, (provider, brand, model)
            separate = CarSearchFilters(brand=brand, model=model)
            assert catalog_search_path(separate, provider) == path, (provider, brand, model)


@pytest.mark.parametrize(
    ("brand", "model", "suffix", "expected"),
    [
        ("VW", "Terramont", "Pro", "Teramont Pro"),
        ("VW", "Терамонт", "Х", "Teramont X"),
        ("Volkswagen", "Tiguan", "Allspace", "Tiguan Allspace"),
        ("Haval", "F7", "X", "F7x"),
        ("Chery", "Tiggo 7", "Pro Max", "Tiggo 7 Pro Max"),
        ("Chery", "Тигго 8 Про", "Макс", "Tiggo 8 Pro Max"),
        ("Geely", "Atlas", "Pro", "Atlas Pro"),
        ("Land Rover", "Range Rover", "Sport", "Range Rover Sport"),
        ("Toyota", "Land Cruiser", "300", "Land Cruiser 300"),
        ("Toyota", "Land Cruiser", "Prado", "Land Cruiser Prado"),
    ],
)
def test_split_model_variant(
    brand: str,
    model: str,
    suffix: str,
    expected: str,
) -> None:
    """Собирает имя из двух полей, не меняет исходный запрос и сохраняет комплектацию."""
    filters = CarSearchFilters(brand=brand, model=model, modification=suffix, trim="Premium")
    result = resolve_catalog_model(filters)
    assert result.model == expected and result.modification is None
    assert result.trim == "Premium"
    assert resolve_catalog_model(result) == result
    assert filters.modification == suffix


@pytest.mark.parametrize(
    "text",
    [
        "Нужен VW Teramont",
        "Нужен VW Teramont, не Teramont Pro",
        "Teramont Pro или Teramont X",
        "Teramont Pro, Teramont X",
        "Teramont, комплектация ProLine",
    ],
)
def test_no_guessing_from_ambiguous_request(text: str) -> None:
    """Не выбирает версию из отрицания, альтернатив или части названия комплектации."""
    filters = CarSearchFilters(brand="VW", model="Terramont", search_request=text)
    assert catalog_search_path(filters, "auto_ru") == "volkswagen/teramont"
    assert catalog_search_path(filters, "drom") == "volkswagen/teramont"


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("BMW X5", "BMW X5 M Sport"),
        ("Volkswagen Golf", "Volkswagen Golf R-Line"),
        ("Mercedes-Benz GLE", "Mercedes-Benz GLE AMG Line"),
    ],
)
def test_equipment_package_is_not_a_model_variant(name: str, text: str) -> None:
    """Сохраняет базовую модель при упоминании спортивного пакета в письме."""
    filters = CarSearchFilters(brand=name, search_request=text)
    assert resolve_catalog_model(filters).model == filters.model


def test_model_suffix_spans_modification_and_trim() -> None:
    """Собирает Pro Max за один проход даже при разделении на два поля."""
    filters = CarSearchFilters(brand="Chery", model="Tiggo 7", modification="Pro", trim="Max")
    resolved = resolve_catalog_model(filters)
    assert resolved.model == "Tiggo 7 Pro Max"
    assert resolved.modification is None and resolved.trim is None
    assert resolve_catalog_model(resolved) == resolved


@pytest.mark.parametrize(
    ("brand", "code", "model"),
    [
        ("Audi", "q4_sportback", "Q4 Sportback e-tron"),
        ("Mercedes-Benz", "gle_klasse_coupe", "GLE Coupe"),
        ("BMW", "2activetourer", "2-Series Active Tourer"),
    ],
)
def test_model_code_in_auto_ru_card(brand: str, code: str, model: str) -> None:
    """Проверяет соответствие кода из URL полному имени модели из заявки."""
    listing = CarListing(
        source="auto_ru",
        external_id="1",
        brand=brand,
        model=code,
        price=Decimal(5000000),
        country="RU",
        currency="RUB",
    )
    assert score_listing(listing, CarSearchFilters(brand=brand, model=model)) is not None


def test_drom_ceed_listing_url() -> None:
    """Принимает используемую Дромом тильду в коде модели Kia Ceed."""
    url = "https://auto.drom.ru/moscow/kia/cee~d/123456789.html"
    assert validate_listing_url(url) == url


def test_suffix_must_belong_to_brand_and_model() -> None:
    """Не назначает Volkswagen Atlas версию Atlas Pro другой марки."""
    filters = CarSearchFilters(brand="VW", model="Atlas", trim="Pro")
    assert resolve_catalog_model(filters).trim == "Pro"
    assert catalog_search_path(filters, "auto_ru") == "volkswagen/atlas"
    assert catalog_search_path(filters, "drom") == "volkswagen/atlas"


async def test_email_resolves_longest_model_before_engine_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Возвращает пропущенное окончание модели до поиска двигателя и сохраняет его индекс."""
    client = AsyncMock()
    client.complete.return_value = json.dumps(
        {"brand": "Chery", "model": "Tiggo 7", "modification": "1.6T"},
    )
    engine = AsyncMock(return_value=None)
    monkeypatch.setattr(workflow, "offer_client", lambda *args, **kwargs: client)
    monkeypatch.setattr(workflow, "lookup_engine", engine)
    filters = await workflow.request_extractor(Settings()).filters("Подберите Чери Тигго 7 Про Макс 1.6T")
    assert engine.await_args is not None
    assert engine.await_args.args[0].model == "Tiggo 7 Pro Max"
    assert filters.model == "Tiggo 7 Pro Max" and filters.modification == "1.6T"


async def test_engine_badge_does_not_replace_catalog_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сохраняет маршрут Teramont Pro при наличии трёхзначного индекса двигателя."""
    providers = {name: AsyncMock() for name in ("auto_ru", "drom")}
    for provider in providers.values():
        provider.search.return_value = []
    filters = CarSearchFilters(brand="VW", model="Terramont Pro", modification="380 TSI")
    await search_marketplaces(
        list(providers), filters, None, provider_factory=providers.__getitem__,
    )
    for provider in providers.values():
        provider.search.assert_awaited_once()
        assert provider.search.await_args.args[0].model == "Teramont Pro"


async def test_teramont_variant_reaches_both_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверяет первый URL с мощностью и отбор по заголовку при общем пути объявления."""
    filters = CarSearchFilters(
        brand="VW",
        model="Terramont",
        trim="Pro",
        city="Москва",
        search_request="Volkswagen Terramont Pro, Москва",
    ).with_catalog_engine(
        CatalogEngine(
            sources=[],
            power_hp=[272],
            displacement_cm3=None,
            marketplace_fuels=[],
            drive=None,
        ),
    )
    base = CarListing(
        source="auto_ru",
        external_id="1",
        brand="Volkswagen",
        model="teramont",
        title="Volkswagen Teramont",
        city="Москва",
        price=Decimal(5000000),
        currency="RUB",
        country="RU",
    )
    pro = base.model_copy(update={"external_id": "2", "title": "Volkswagen Teramont Pro II"})
    other = base.model_copy(update={"external_id": "3", "title": "Volkswagen Teramont X"})
    drom_pro = pro.model_copy(update={"source": "drom", "model": "teramont_pro"})
    auto, drom = AutoRuProvider(), DromProvider()
    fetch_auto = AsyncMock(return_value=[base, pro, other])
    fetch_drom = AsyncMock(return_value=[base, drom_pro, other])
    monkeypatch.setattr(auto, "fetch_listings", fetch_auto)
    monkeypatch.setattr(drom, "_fetch", fetch_drom)

    assert await auto.search(filters) == [pro]
    assert await drom.search(filters) == [drom_pro]
    assert urlsplit(fetch_auto.await_args_list[0].args[0]).path == (
        "/moskva/cars/volkswagen/teramont-pro/all/"
    )
    assert (
        urlsplit(fetch_drom.await_args_list[0].args[0]).path == "/moscow/volkswagen/teramont_pro/"
    )
    resolved = resolve_catalog_model(filters)
    assert resolved.model == "Teramont Pro" and resolved.trim is None
    assert score_listing(pro, resolved) is not None
    assert score_listing(other, resolved) is None
    assert score_listing(base, resolved) is None


@pytest.mark.parametrize("catalog", ["auto_ru_catalog", "drom_catalog", "avito_paths"])
def test_unique_catalog_routes(catalog: str) -> None:
    """Выявляет перезаписанные при импорте ключи, в том числе с разными маршрутами."""
    directory = Path(__file__).resolve().parents[1] / "backend/app/catalog"
    source = (directory / f"{catalog}.py").read_text(encoding="utf-8")
    assignments = [
        node for node in ast.parse(source).body
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Dict)
    ]
    assert assignments
    for assignment in assignments:
        routes = {}
        for key, value in zip(assignment.value.keys, assignment.value.values, strict=True):
            model = ast.literal_eval(key)
            assert model not in routes, (model, routes.get(model), ast.unparse(value))
            routes[model] = ast.unparse(value)


def test_prado_series_routes_and_generation_evidence() -> None:
    """Поиск Prado 250 идёт по каталогу Prado и не принимает другое поколение."""
    filters = resolve_catalog_model(
        CarSearchFilters(brand="Toyota", model="Land Cruiser Prado 250 Series"),
    )
    assert catalog_search_path(filters, "auto_ru") == "toyota/land_cruiser_prado/23669252"
    assert catalog_search_path(filters, "drom") == "toyota/land_cruiser_prado/generation5"
    car = CarListing(
        source="auto_ru",
        external_id="1",
        brand="Toyota",
        model="Land Cruiser Prado",
        title="Toyota Land Cruiser Prado 250 Series",
        price=10_990_000,
        country="RU",
        currency="RUB",
    )
    assert score_listing(car, filters) is not None
    assert score_listing(car.model_copy(update={"title": "Prado 150 Series"}), filters) is None
    drom = car.model_copy(
        update={
            "source": "drom",
            "title": "Prado",
            "extra": {"attributes": {"Поколение": "5 поколение"}},
        },
    )
    assert score_listing(drom, filters) is not None
