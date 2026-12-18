"""Регрессии прямого поиска и ручного подтверждения версии из объявления."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.trim import TrimScope
from app.domain.trim_equipment import TrimEquipment, matching_options, seller_claims_maximum
from app.providers.base import ProviderUnavailable
from app.providers.codex_search import CodexSearchProvider
from app.providers.trim_catalog import DromTrimCatalog
from app.services.offer_diagnostics import OfferDiagnostics
from app.services.trim_review import TrimReview


def _listing(identifier: int, description: str = "") -> CarListing:
    """Возвращает подтверждённую карточку Дрома без заводского названия версии."""
    return CarListing(
        source="drom",
        external_id=str(identifier),
        source_url=f"https://auto.drom.ru/novosibirsk/toyota/camry/{identifier}.html",
        title="Toyota Camry",
        brand="Toyota",
        model="Camry",
        year=2026,
        color="black",
        fuel_type="hybrid",
        price=Decimal(4_570_000),
        mileage_km=0,
        currency="RUB",
        country="RU",
        published_at=datetime.now(UTC) - timedelta(days=1),
        description_original=description,
        extra={
            "details_fetched_at": "2026-12-11",
            "engine_volume_display": "2,0 л",
            "attributes": {"Поколение": "10 поколение, рестайлинг"},
        },
    )


@pytest.mark.parametrize("web_fails", [False, True])
async def test_catalog_finds_camry_outside_web_results(web_fails: bool) -> None:
    """Сохраняет шестую Camry при пустом веб-поиске, таймауте и отказе второй площадки."""
    client = AsyncMock()
    if web_fails:
        client.complete_structured.side_effect = TimeoutError()
    else:
        client.complete_structured.return_value = json.dumps({"status": "ok", "urls": []})
    auto, drom = AsyncMock(), AsyncMock()
    auto.search.side_effect = ProviderUnavailable("unavailable")
    car = _listing(
        209629386,
        "Toyota Camry XV85. Максимальная комплектация. "
        "Проекционный дисплей (HUD), массаж передних сидений и вентиляция задних сидений.",
    )
    drom.search.return_value = [_listing(101000000 + i) for i in range(5)] + [car]
    provider = CodexSearchProvider(client=client, auto_ru=auto, drom=drom)
    filters = CarSearchFilters(
        brand="Toyota",
        model="Camry",
        generation_code="XV80",
        restyling="any",
        trim_level="maximum",
        search_colors=["black"],
        fuel_type="hybrid",
        engine_volume_cm3=2000,
        year_from=2026,
        search_recent_days=14,
        sort_by_price=True,
    )
    results = await provider.search(filters)
    auto.search.assert_awaited_once()
    drom.search.assert_awaited_once()
    assert car in results and await provider.get_listing(car.external_id) == car
    diagnostics = OfferDiagnostics()
    review = TrimReview(None)
    await review.load(results)
    assert not review.confirmed(car, diagnostics)
    summary = diagnostics.summary()
    assert car.source_url and car.source_url in summary
    assert "Максимальная со слов продавца" in summary and "HG Premium (Китай)" in summary
    assert "Вентиляция задних сидений" in summary and "Проекционный дисплей" in summary
    assert "Нужна ручная проверка" in summary


@pytest.mark.parametrize("badge", ["85", "XV85 2026 (Рестайлинг)", "Camry XV85", "Full Max"])
async def test_body_code_from_analysis_does_not_hide_equipment(badge: str) -> None:
    """Индекс кузова, ошибочно извлечённый как версия, не мешает сравнению с каталогом."""
    car = _listing(
        209629386, "Toyota Camry XV85 2026 (Рестайлинг). Максимальная комплектация. HUD."
    )
    car.extra["equipment_display"] = badge
    review = TrimReview(None)
    diagnostics = OfferDiagnostics()
    await review.load([car])
    assert not review.confirmed(car, diagnostics)
    summary = diagnostics.summary()
    assert "Максимальная со слов продавца" in summary and "Проекционный дисплей" in summary
    assert f"«{badge}»" not in summary


async def test_catalog_and_web_results_merged_without_duplicate_downloads() -> None:
    """Проверяет оба источника, удаляет дубли и отбрасывает старые прямые объявления."""
    client, auto, drom = AsyncMock(), AsyncMock(), AsyncMock()
    first, second, old = _listing(12345678), _listing(12345679), _listing(12345680)
    old.published_at = datetime.now(UTC) - timedelta(days=80)
    client.complete_structured.return_value = json.dumps(
        {
            "status": "ok",
            "urls": [first.source_url, second.source_url],
        }
    )
    auto.search.return_value = []
    drom.search.return_value = [first, old]
    drom.get_listing_by_url.return_value = second
    provider = CodexSearchProvider(client=client, auto_ru=auto, drom=drom)
    results = await provider.search(
        CarSearchFilters(brand="Toyota", model="Camry", search_recent_days=14)
    )
    assert results == [first, second]
    drom.get_listing_by_url.assert_awaited_once_with(second.source_url)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Топовая комплектация (Full Max)", True),
        ("Полный фарш!", True),
        ("Максимальная комплектация, без пробега", True),
        ("Комплектация — максимальная", True),
        ("Не максимальная комплектация.", False),
        ("Привезём под заказ авто в топовой комплектации", False),
        ("Максимальная скорость 210 км/ч", False),
        ("Без HUD и вентиляции", False),
    ],
)
def test_seller_claim_is_specific_to_car(text: str, expected: bool) -> None:
    """Исключает отрицания и рекламные предложения других машин."""
    assert seller_claims_maximum(_listing(12345678, text)) is expected


async def test_options_are_checked_against_top_version_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сопоставляет опции с подтверждённой страницей версии и не присваивает уровень."""
    scope = TrimScope("BMW", "X3", 2024, "G01", True, "Китай", "petrol", 1998)
    base = "https://www.drom.ru/catalog/bmw/x3/"
    client = AsyncMock()
    client.complete_structured.return_value = json.dumps(
        {
            "pages": [{"index": 0, "url": base + "g_2022_345/"}],
        }
    )
    page = """
    <h1>BMW X3 рестайлинг G01</h1><p>Рынок сбыта: Китай.</p>
    <table><tr><td>2.0 л, бензин</td></tr>
    <tr><td><a href="/catalog/bmw/x3/12/">Pro</a><span>Максимальная</span></td>
    <td>01.2022 - н.в.</td></tr>
    <tr><td><a href="/catalog/bmw/x3/10/">City</a><span>Предмаксимальная</span></td>
    <td>01.2022 - н.в.</td></tr></table>"""
    detail = """
    <h1>BMW X3 Pro (01.2022 - н.в.)</h1><table>
    <tr><td>Проекционный дисплей</td><td><svg><use xlink:href="#yes"/></svg></td></tr>
    <tr><td>Люк</td><td>—</td></tr>
    <tr><td>Климат-контроль</td><td><svg><use xlink:href="#yes"/></svg></td></tr>
    </table>"""
    load = AsyncMock(side_effect=[page, detail])
    monkeypatch.setattr("app.providers.trim_catalog._load_page", load)
    catalog = DromTrimCatalog(client)
    car = _listing(12345678, "Топовая комплектация. HUD и люк. Без климат-контроля.")
    car = car.model_copy(
        update={
            "brand": "BMW",
            "model": "X3",
            "year": 2024,
            "title": "BMW X3 (G01) China Market Рестайлинг",
            "engine_volume_cm3": 1998,
            "fuel_type": "petrol",
        }
    )
    review = TrimReview(catalog)
    named = car.model_copy(update={"extra": {"equipment_display": "Pro"}})
    await review.load([car, named])
    assert "pro" in review.tables[scope]
    assert load.await_count == 2 and load.await_args and load.await_args.args[1] == base + "12/"
    assert review.options[scope] == [
        TrimEquipment("Pro", ("Проекционный дисплей", "Климат-контроль"))
    ]
    assert matching_options(car, review.options[scope][0]) == ["Проекционный дисплей"]
    diagnostics = OfferDiagnostics()
    assert not review.confirmed(car, diagnostics)
    assert "Проекционный дисплей" in diagnostics.summary()
