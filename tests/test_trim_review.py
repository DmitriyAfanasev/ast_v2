"""Регрессии по заявке Camry и автоматическому подтверждению уровня комплектации."""

import asyncio
import json
from dataclasses import replace
from decimal import Decimal
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import httpx
import pytest
from app.core.config import Settings
from app.domain.markup import Markup
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.trim import TrimRank, TrimScope
from app.domain.trim_equipment import TrimEquipment
from app.llm.vehicle_request import EmailSearchRequest, extract_request
from app.offers.cards.rules import rejection_reasons
from app.offers.contracts import PreparedOffer
from app.offers.diagnostics.report import OfferDiagnostics
from app.offers.search.filters import marketplace_filters
from app.offers.selection.ranking import score_listing
from app.offers.trim_review import TrimBenchmark, TrimReview
from app.providers.codex_search import _search_pages
from app.providers.trim_catalog import DromTrimCatalog, _download_pages, parse_trim_table
from app.services import offer_workflow as workflow

REQUEST = EmailSearchRequest(
    subject="Camry",
    body=(
        "Toyota Camry , кузов 85 , рест\nгод: 2026\nмотор — 2 л. , ГИБРИД\n"
        "цвет кузова – черный\nкомплектация — максимальная"
    ),
)
TITLE = "Toyota Camry IX (XV80) China Market Рестайлинг, 2026"


def _car(name: str, index: int = 1) -> CarListing:
    """Создаёт карточку с обозначениями Авто.ру и округлённым объёмом."""
    return CarListing(
        source="auto_ru",
        external_id=str(index),
        brand="Toyota",
        model="camry",
        title=TITLE,
        year=2026,
        fuel_type="hybrid",
        price=Decimal(4_750_000 + index),
        color="black",
        currency="RUB",
        country="RU",
        mileage_km=50,
        extra={"engine_volume_display": "2,0 л", "attributes": {"Комплектация": name}},
        equipment=["Климат-контроль"],
    )


async def _filters() -> CarSearchFilters:
    """Воспроизводит ошибочный ответ модели из письма с индексом кузова."""
    client = AsyncMock()
    client.complete.return_value = json.dumps(
        {
            "brand": "Toyota",
            "model": "Camry 85",
            "body_type": "85",
            "modification": "85",
            "year_from": 2026,
            "trim": "максимальная",
            "fuel_type": "petrol",
            "color": "чёрный",
        }
    )
    return await extract_request(REQUEST, client)


@pytest.mark.parametrize("mode", ["match", "missing", "negated", "no_sources", "unavailable"])
async def test_preliminary_web_benchmark_without_market(
    mode: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Допускает BMW без рынка по веб-ориентиру, но требует источники и ключевые опции."""
    car = _car("740d xDrive").model_copy(update={
        "brand": "BMW",
        "model": "7 серии",
        "title": "BMW 7 серии 740d xDrive (G70), 2026",
        "fuel_type": "diesel",
        "equipment": ["Вентиляция передних сидений", "Проекционный дисплей"],
    })
    if mode == "missing":
        car = car.model_copy(update={"equipment": ["Проекционный дисплей"]})
    if mode == "negated":
        car = car.model_copy(update={
            "equipment": ["Нет вентиляции передних сидений", "Проекционный дисплей"],
        })
    client = AsyncMock()
    client.complete_structured.return_value = json.dumps({
        "name": "Верхнее оснащение 740d",
        "context": "Ориентир для Европы; рынок экземпляра неизвестен.",
        "features": ["Вентиляция передних сидений", "Проекционный дисплей"],
        "sources": [] if mode == "no_sources" else ["https://example.com/bmw/specification"],
    })
    if mode == "unavailable":
        client.complete_structured.side_effect = TimeoutError
    review = TrimReview(DromTrimCatalog(client))
    diagnostics = OfferDiagnostics()
    await review.load([car])
    assert review.confirmed(car, diagnostics) == (mode == "match")
    await review.load([car])
    assert client.complete_structured.await_count == 1
    if mode == "match":
        summary = diagnostics.summary()
        assert "Предварительно подходит" in summary
        assert "Подходящих вариантов не найдено" not in summary
        assert "рынок экземпляра неизвестен" in summary
        assert "https://example.com/bmw/specification" in summary
    else:
        assert "ручной проверки" in diagnostics.summary()
    if mode == "unavailable":
        assert "source=auto_ru id=1 error=TimeoutError duration_seconds=" in caplog.text


async def test_web_benchmark_does_not_override_known_lower_trim() -> None:
    """Не заменяет известную младшую комплектацию приблизительным веб-ориентиром."""
    client = AsyncMock()
    review = TrimReview(DromTrimCatalog(client))
    car = _car("Elite")
    await review.load([car])
    diagnostics = OfferDiagnostics()
    assert not review.confirmed(car, diagnostics)
    assert "ниже максимальной" in diagnostics.summary()
    client.complete_structured.assert_not_awaited()


async def test_camry_request_and_generation() -> None:
    """Сохраняет поколение отдельно от модели и отсеивает неверные двигатель и рестайлинг."""
    filters = await _filters()
    search = marketplace_filters(filters)
    assert (search.brand, search.model, search.generation_code) == ("Toyota", "Camry", "XV80")
    assert search.restyling == "any" and search.trim_level == "maximum"
    assert filters.trim is filters.body_type is filters.modification is None
    assert (search.fuel_type, search.nominal_engine_volume_cm3) == ("hybrid", 2000)
    pages = [urlsplit(url) for url in _search_pages(search)]
    assert {page.hostname for page in pages} == {"auto.ru", "auto.drom.ru"}
    assert all("/toyota/camry/" in page.path for page in pages)
    car = _car("Premium")
    assert score_listing(car, filters) is not None
    for changes, reason in (
        ({"title": TITLE.replace("XV80", "XV70")}, "generation_code"),
        ({"title": "Toyota Camry Рестайлинг"}, "generation_code"),
        ({"title": TITLE.replace("Рестайлинг", "")}, "restyling"),
        ({"fuel_type": "petrol"}, "fuel_type"),
        ({"engine_volume_cm3": 2487}, "nominal_engine_volume_cm3"),
    ):
        wrong = car.model_copy(update=changes)
        assert score_listing(wrong, filters) is None
        assert rejection_reasons(wrong, filters) == [reason]


@pytest.mark.parametrize(
    ("text", "maximum", "fuel"),
    [
        ("топовая комплектация, гибрид", True, "hybrid"),
        ("полный фарш, бензин или гибрид", True, "petrol"),
        ("желательно максимальная комплектация, можно гибрид", False, "petrol"),
        ("не максимальная, бензин без гибридов", False, "petrol"),
        ("максимальная цена 4 млн, бензин", False, "petrol"),
        ("максимальная комплектация не обязательна, бензин", False, "petrol"),
    ],
)
async def test_level_is_separate_from_named_trim(text: str, maximum: bool, fuel: str) -> None:
    """Сохраняет явно названную версию и различает обязательные и желательные признаки."""
    client = AsyncMock()
    client.complete.return_value = json.dumps(
        {
            "brand": "BMW",
            "model": "X3",
            "trim": "M Sport",
            "fuel_type": "petrol",
        }
    )
    filters = await extract_request(f"BMW X3 M Sport, {text}", client)
    assert filters.trim == "M Sport" and bool(filters.trim_level) == maximum
    assert filters.fuel_type == fuel


async def test_camry_75_and_unrelated_numbers() -> None:
    """Отличает разговорный индекс от пробега и заводского обозначения AXVH85."""
    client = AsyncMock()
    client.complete.return_value = '{"brand":"Toyota","model":"Camry"}'
    filters = await extract_request("Toyota Camry 75", client)
    assert (filters.generation_code, filters.restyling) == ("XV70", "any")
    for text in ("Camry 85 тыс. км", "Camry AXVH85", "Camry пробег 85 000 км"):
        assert (await extract_request(text, client)).generation_code is None


async def test_camry_manual_review_and_confirmed_level() -> None:
    """Проверяет границы справочника и точное совпадение полного имени версии."""
    review = TrimReview(None)
    diagnostics = OfferDiagnostics()
    await review.load([_car("Premium")])
    for name in ("HG Premium", "Premium", "2.0HG CVT Premium"):
        assert review.confirmed(_car(name), diagnostics)
    for name in ("Sports Plus", "Premium Plus", "Premium+", "", "максимальная", "Elite"):
        assert not review.confirmed(_car(name), diagnostics)
    assert "ниже максимальной" in diagnostics.summary()
    for changes in (
        {"title": "Toyota Camry (XV80) рестайлинг"},
        {"year": 2027},
        {"fuel_type": "petrol"},
    ):
        assert not review.confirmed(_car("Premium").model_copy(update=changes), diagnostics)


@pytest.mark.parametrize("changed", [None, "Sports Plus", ""])
async def test_unconfirmed_maximum_is_offered_only_as_an_alternative(
    monkeypatch: pytest.MonkeyPatch,
    changed: str | None,
) -> None:
    """При смене версии не выдаёт Sports Plus за максимум, но допускает её как замену."""
    filters = await _filters()
    provider = AsyncMock()
    cards = [_car("Sports Plus", i) for i in (1, 2)]
    provider.search.return_value = cards
    refreshed = _car(changed) if changed is not None else cards[0]
    first = (
        [_car("Premium"), refreshed, refreshed] if changed is not None else [cards[0], refreshed]
    )
    provider.get_listing.side_effect = lambda key: first.pop(0) if key == "1" else cards[1]
    monkeypatch.setattr(workflow.ExtractVehicleRequests, "filters", AsyncMock(return_value=filters))
    monkeypatch.setattr(workflow, "get_provider", lambda _: provider)
    render = AsyncMock(return_value=PreparedOffer(b"pdf", None))
    monkeypatch.setattr(workflow, "_render_candidate", render)
    diagnostics = OfferDiagnostics()
    result = await workflow.prepare_offer(
        REQUEST,
        Settings(enabled_providers="auto_ru"),
        Decimal(0),
        Markup(Decimal(0), Decimal(0)),
        diagnostics=diagnostics,
    )
    assert result and result.pdf == b"pdf"
    candidate, _, selected_filters, *_ = render.await_args.args
    assert candidate.listing.external_id == "1"
    assert selected_filters.trim_level is None and selected_filters.color is None
    summary = diagnostics.summary()
    assert "Карточек для ручной проверки комплектации — 2" in summary
    assert "Подходящих вариантов не найдено" not in summary
    assert summary.count("Нужна ручная проверка «Sports Plus»") == (1 if changed == "" else 2)
    assert "Поколение — XV80" in summary and "Топливо — гибрид" in summary
    assert "другая модель" not in summary


async def test_other_generation_does_not_consume_description_analysis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сохраняет причину отсева без запуска анализа оснащения другого поколения."""
    filters = await _filters()
    car = _car("Premium").model_copy(
        update={
            "title": TITLE.replace("XV80", "XV70"),
            "description_original": "Максимальная комплектация",
        }
    )
    provider = AsyncMock()
    provider.search.return_value = [car]
    provider.get_listing.return_value = car
    analyze = AsyncMock()
    monkeypatch.setattr(workflow.ExtractVehicleRequests, "filters", AsyncMock(return_value=filters))
    monkeypatch.setattr(workflow, "get_provider", lambda _: provider)
    monkeypatch.setattr(workflow, "_analyze_detail", analyze)
    diagnostics = OfferDiagnostics()
    result = await workflow.prepare_offer(
        REQUEST,
        Settings(enabled_providers="auto_ru"),
        Decimal(0),
        Markup(Decimal(0), Decimal(0)),
        diagnostics=diagnostics,
    )
    assert result is None and "индекс поколения" in diagnostics.summary()
    analyze.assert_not_awaited()


async def test_confirmed_trim_in_next_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Доходит до шестой карточки после пяти дешёвых комплектаций без подтверждения."""
    filters = (await _filters()).model_copy(update={"color": None, "search_request": ""})
    cards = [_car("Elite", i) for i in range(5)] + [_car("HG Premium", 5)]
    provider = AsyncMock()
    provider.search.return_value = cards
    provider.get_listing.side_effect = [*cards, cards[-1]]
    monkeypatch.setattr(workflow.ExtractVehicleRequests, "filters", AsyncMock(return_value=filters))
    monkeypatch.setattr(workflow, "get_provider", lambda _: provider)
    monkeypatch.setattr("app.offers.scenarios.evaluate_candidate.proposal_features", lambda _: ["Климат-контроль"])
    render = AsyncMock(return_value=PreparedOffer(b"pdf", None))
    monkeypatch.setattr(workflow, "_render_candidate", render)
    result = await workflow.prepare_offer(
        REQUEST,
        Settings(enabled_providers="auto_ru"),
        Decimal(0),
        Markup(Decimal(0), Decimal(0)),
    )
    assert result and result.pdf == b"pdf"
    assert render.await_args and render.await_args.args[0].listing.external_id == "5"


SCOPE = TrimScope("BMW", "X3", 2024, "G01", True, "Китай", "petrol", 1998)
HTML = """
<h1>BMW X3 рестайлинг, G01</h1><p>Рынок сбыта: Китай.</p>
<table>
<tr><td>2.0 л, бензин <a href="/catalog/bmw/engine/b48/">B48</a></td></tr>
<tr><td><a href="/catalog/bmw/x3/1/">2.0 AT Pro</a><span>Максимальная</span></td>
<td>08.2022 - 09.2024</td></tr>
<tr><td><a href="/catalog/bmw/x3/2/">Sport</a><span>Предмаксимальная</span></td>
<td>08.2022 - н.в.</td></tr>
<tr><td>2.0 л, бензин, гибрид</td></tr>
<tr><td><a href="/catalog/bmw/x3/3/">Sport</a><span>Максимальная</span></td>
<td>08.2022 - н.в.</td></tr>
</table>
"""


def test_catalog_requires_matching_scope_and_exact_rank() -> None:
    """Не переносит уровень с другого рынка, года, поколения или двигателя."""
    table = parse_trim_table(HTML, SCOPE)
    assert table["pro"] == TrimRank.MAXIMUM and table["sport"] == TrimRank.LOWER
    for other in (
        replace(SCOPE, market="Япония"),
        replace(SCOPE, generation="G45"),
        replace(SCOPE, year=2021),
        replace(SCOPE, volume_cm3=3000),
        replace(SCOPE, facelift=False),
    ):
        assert not parse_trim_table(HTML, other)


async def test_only_verified_catalog_pages_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """Исключает посторонние ссылки, неподтверждённые ответы модели и сбои каталога."""
    client = AsyncMock()
    catalog = DromTrimCatalog(client)
    load = AsyncMock(return_value=HTML)
    monkeypatch.setattr("app.providers.trim_catalog._load_page", load)
    for url in ("https://example.com/", "https://www.drom.ru/catalog/bmw/x3/g_2021_123/"):
        client.complete_structured.return_value = json.dumps({"pages": [{"index": 0, "url": url}]})
        result = await catalog.lookup([SCOPE])
        if "example" in url:
            assert not result
            load.assert_not_awaited()
        else:
            assert result[SCOPE]["pro"] == TrimRank.MAXIMUM
            load.assert_awaited_once()
    client.complete_structured.side_effect = TimeoutError()
    assert not await catalog.lookup([SCOPE])


async def test_catalog_is_shared_by_scope_and_only_for_named_versions() -> None:
    """Группирует одинаковые версии разных продавцов и сверяет названия с одной таблицей."""
    catalog = AsyncMock()
    catalog.equipment.return_value = {}
    catalog.lookup.return_value = {SCOPE: {"pro": TrimRank.MAXIMUM, "sport": TrimRank.LOWER}}
    review = TrimReview(catalog)
    diagnostics = OfferDiagnostics()
    cars = [
        _car(name, index).model_copy(
            update={
                "brand": "BMW",
                "model": "X3",
                "year": 2024,
                "engine_volume_cm3": 1998,
                "title": "BMW X3 (G01) China Market Рестайлинг",
                "fuel_type": "petrol",
            }
        )
        for index, name in enumerate(("", "Pro", "Sport", "Pro Plus"))
    ]
    await review.load(cars[:1])
    catalog.equipment.assert_awaited_once_with([SCOPE])
    catalog.lookup.assert_not_awaited()
    await review.load(cars)
    await review.load(cars[1:])
    catalog.lookup.assert_awaited_once_with([SCOPE])
    assert [review.confirmed(car, diagnostics) for car in cars] == [False, True, False, False]


async def test_catalog_waits_for_a_free_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Четвёртая страница дожидается соединения, одинаковые URL читаются однократно."""
    active = 0
    calls: list[str] = []

    async def read(http: httpx.AsyncClient, url: str) -> str:
        """Моделирует три занятых соединения на время переключения задач."""
        nonlocal active
        calls.append(url)
        active += 1
        try:
            if active > 3:
                return ""
            await asyncio.sleep(0)
            return url
        finally:
            active -= 1

    monkeypatch.setattr("app.providers.trim_catalog._load_page", read)
    urls = list("abcdefg")
    assert await _download_pages([*urls, "a"]) == {url: url for url in urls}
    assert sorted(calls) == urls


async def test_catalog_retries_unavailable_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    """После временной ошибки получает таблицу и повторно использует её страницу."""
    client = AsyncMock()
    url = "https://www.drom.ru/catalog/bmw/x3/g_2021_123/"
    client.complete_structured.return_value = json.dumps({"pages": [{"index": 0, "url": url}]})
    catalog = DromTrimCatalog(client).for_request()
    load = AsyncMock(side_effect=["", HTML, HTML, HTML, HTML])
    monkeypatch.setattr("app.providers.trim_catalog._load_page", load)
    assert not await catalog.lookup([SCOPE])
    assert (await catalog.lookup([SCOPE]))[SCOPE]["pro"] == TrimRank.MAXIMUM
    assert (await catalog.equipment([SCOPE]))[SCOPE] == []
    assert sum(call.args[1] == url for call in load.await_args_list) == 2


async def test_trim_benchmarks_group_by_engine_and_ignore_fetch_time() -> None:
    """Два двигателя сверяются независимо, повторное чтение машины не требует новой справки."""
    car = _car("740d").model_copy(update={
        "brand": "BMW", "model": "7 серии", "title": "BMW G70", "engine_volume_cm3": 2993,
        "equipment": ["Вентиляция передних сидений", "Проекционный дисплей"],
    })
    other = car.model_copy(update={"external_id": "2", "engine_volume_cm3": 1998})
    again = car.model_copy(update={"extra": {**car.extra, "details_fetched_at": "later"}})
    started = asyncio.Event()
    calls: list[int] = []

    class Catalog(DromTrimCatalog):
        """Отвечает справкой только для трёхлитровой версии."""

        async def benchmark(self, listing: CarListing) -> TrimBenchmark | None:
            """Не даёт первому запросу завершиться до начала второго."""
            engine = listing.engine_volume_cm3
            assert engine is not None
            calls.append(engine)
            if len(calls) == 2:
                started.set()
            await started.wait()
            if engine != 2993:
                return None
            return TrimBenchmark(
                TrimEquipment("Пакет", tuple(car.equipment)),
                "Справочник",
                ("https://example.com/spec",),
            )

    review = TrimReview(Catalog(AsyncMock()))
    async with asyncio.timeout(3):
        await review.load([car, other])
        await review.load([again])
    assert sorted(calls) == [1998, 2993]
    assert review.confirmed(again, OfferDiagnostics())
    assert not review.confirmed(other, OfferDiagnostics())
