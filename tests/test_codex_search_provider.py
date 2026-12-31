"""Проверки поиска Codex и обязательной проверки найденных карточек."""

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, call
from urllib.parse import parse_qs, urlsplit

import pytest
from app.core.config import Settings
from app.domain.listing_data import LISTING_IN_STOCK_FIELD
from app.domain.schemas import CarListing, CarSearchFilters
from app.providers.auto_ru import AutoRuProvider
from app.providers.base import ProviderUnavailable
from app.providers.codex_search import CodexSearchProvider
from app.providers.registry import get_provider

URL = "https://auto.ru/cars/used/sale/bmw/x5/1234567890-abcdef12/"


def search_params(prompt: str, prefix: str) -> dict[str, list[str]]:
    """Извлекает параметры поискового адреса независимо от порядка ключей."""
    url = next(url for url in re.findall(r'https://[^\s"<>]+', prompt) if url.startswith(prefix))
    return parse_qs(urlsplit(url.rstrip(".,)")).query)


async def test_discovery_timeout_keeps_matching_gearbox_from_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сохраняет подходящее объявление из каталога при тайм-ауте поиска ссылок.

    :param monkeypatch: Подмена сетевой загрузки выдачи и карточек.
    """
    robot = CarListing(
        source="auto_ru",
        external_id="1234567890-abcdef12",
        source_url=URL,
        brand="BMW",
        model="X5",
        title="BMW X5",
        price=9_000_000,
        currency="RUB",
        country="RU",
        transmission="robot",
        extra={"details_fetched_at": datetime.now(UTC).isoformat()},
    )
    manual = robot.model_copy(update={"external_id": "2", "transmission": "manual"})
    auto = AutoRuProvider(transport=AsyncMock())
    monkeypatch.setattr(auto, "fetch_listings", AsyncMock(return_value=[manual, robot]))
    client = AsyncMock()
    client.complete_structured.side_effect = TimeoutError
    drom = AsyncMock()
    drom.search.return_value = []
    provider = CodexSearchProvider(client=client, auto_ru=auto, drom=drom)
    filters = CarSearchFilters(brand="BMW", model="X5", transmission="automatic или robot")
    assert await provider.search(filters) == [robot]


async def test_catalog_timeout_retains_completed_auto_ru_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Медленная вторая карточка общего профиля не обнуляет первую проверенную."""
    settings = Settings(_env_file=None, auto_ru_browser_profile_path="profile")
    monkeypatch.setattr("app.providers.codex_search.get_settings", lambda: settings)
    monkeypatch.setattr("app.providers.codex_search._AUTO_CATALOG_TIMEOUT", 0.1)
    first = CarListing(
        source="auto_ru",
        external_id="1234567890-abcdef12",
        source_url=URL,
        brand="Mercedes-Benz",
        model="E-Class",
        title="Mercedes-Benz E 300",
        price=9_000_000,
        currency="RUB",
        country="RU",
    )
    second = first.model_copy(update={"source_url": URL.replace("abcdef12", "abcdef13")})

    async def detail(url: str) -> CarListing:
        """Возвращает первую карточку и ожидает отмены второй."""
        if url == first.source_url:
            return first
        return await asyncio.Future[CarListing]()

    auto = AsyncMock()
    auto.search.return_value = [first, second]
    auto.get_listing_by_url.side_effect = detail
    drom = AsyncMock()
    drom.search.return_value = []
    client = AsyncMock()
    provider = CodexSearchProvider(client=client, auto_ru=auto, drom=drom)
    filters = CarSearchFilters(brand="Mercedes-Benz", model="E-Class", modification="E 300")
    assert await provider.search(filters) == [first]
    assert auto.get_listing_by_url.await_count == 2
    client.complete_structured.assert_not_awaited()


async def test_mercedes_discovery_uses_catalogs_and_checks_the_badge() -> None:
    """Запускает два отдельных поиска и проверяет каждый найденный индекс и дату."""
    base = "https://auto.drom.ru/moscow/mercedes-benz/e-class/"
    urls = [base + f"{index}.html" for index in range(12345678, 12345682)]
    client = AsyncMock()
    client.complete_structured.side_effect = [
        json.dumps({"status": "ok", "urls": [urls[0], urls[2], urls[3]]}),
        json.dumps({"status": "ok", "urls": [urls[1]]}),
    ]
    drom = AsyncMock()
    drom.search.return_value = []
    auto = AsyncMock()
    auto.search.return_value = []
    drom.get_listing_by_url.side_effect = [
        CarListing(
            source="drom",
            external_id=url.rsplit("/", 1)[-1],
            source_url=url,
            brand="Mercedes-Benz",
            model="E-Class",
            price=9_000_000,
            currency="RUB",
            country="RU",
            published_at=(datetime.now(UTC) - timedelta(days=age)).isoformat(),
            extra={"equipment_display": trim},
        )
        for url, trim, age in zip(
            [urls[0], urls[2], urls[3], urls[1]],
            ["E 200 AT", "E 300 AT", "E 300 AT", "E 350 AT"],
            [1, 20, 1, 1],
            strict=True,
        )
    ]
    provider = CodexSearchProvider(client=client, auto_ru=auto, drom=drom)
    filters = CarSearchFilters(
        brand="Mercedes-Benz",
        model="E-Class",
        modification="E 300 или E 350",
        year_from=2026,
        search_in_stock=True,
        search_no_damage=True,
        search_max_mileage_km=10_000,
        search_recent_days=14,
    )
    listings = await provider.search(filters)
    assert [listing.source_url for listing in listings] == [urls[3], urls[1]]
    for listing in listings:
        assert await provider.get_listing(listing.external_id) == listing
    expected_variants = [
        call(filters.model_copy(update={"modification": f"E {index}"})) for index in ("300", "350")
    ]
    assert auto.search.await_args_list == drom.search.await_args_list == expected_variants
    for request, index in zip(
        client.complete_structured.await_args_list, ("300", "350"), strict=True
    ):
        prompt = request.args[0][0]["content"]
        assert f"https://auto.ru/rossiya/cars/mercedes/e_klasse-{index}/all/?" in prompt
        assert "https://auto.drom.ru/mercedes-benz/e-class/?" in prompt
        assert f'"modification": "E {index}"' in prompt
        auto_params = search_params(prompt, "https://auto.ru/")
        drom_params = search_params(prompt, "https://auto.drom.ru/")
        assert auto_params["top_days"] == ["14"] and auto_params["year_from"] == ["2026"]
        assert drom_params["unsold"] == ["1"] and drom_params["damaged"] == ["2"]
        assert drom_params["minyear"] == ["2026"] and drom_params["maxprobeg"] == ["10000"]


async def test_mercedes_catalog_keeps_drom_results_when_auto_ru_unavailable() -> None:
    """Сохраняет подтверждённую карточку с Дрома при сбое Авто.ру."""
    url = "https://auto.drom.ru/moscow/mercedes-benz/e-class/12345678.html"
    published = datetime.now(UTC).isoformat()
    car = CarListing(
        source="drom",
        external_id="12345678",
        source_url=url,
        brand="Mercedes-Benz",
        model="E-Class",
        price=9_000_000,
        currency="RUB",
        country="RU",
        published_at=published,
        extra={"equipment_display": "E 300 AT", "details_fetched_at": published},
    )
    drom = AsyncMock()
    drom.search.side_effect = [[car], []]
    auto = AsyncMock()
    auto.search.side_effect = ProviderUnavailable("unavailable")
    client = AsyncMock()
    client.complete_structured.return_value = '{"status":"unavailable","urls":[]}'
    provider = CodexSearchProvider(client=client, auto_ru=auto, drom=drom)
    filters = CarSearchFilters(
        brand="Mercedes-Benz",
        model="E-Class",
        modification="E 300 или E 350",
        search_in_stock=True,
        search_recent_days=14,
    )
    assert await provider.search(filters) == [car]
    assert await provider.get_listing(car.external_id) == car
    assert (
        auto.search.await_args_list
        == drom.search.await_args_list
        == [
            call(filters.model_copy(update={"modification": f"E {index}"}))
            for index in ("300", "350")
        ]
    )
    client.complete_structured.assert_awaited_once()
    assert '"modification": "E 350"' in client.complete_structured.await_args.args[0][0]["content"]


@pytest.mark.asyncio
async def test_stock_filter_applies_to_initial_and_supplemental_results() -> None:
    """Отклоняет снятую с продажи карточку и вариант под заказ в обоих этапах поиска."""
    drom_url = "https://auto.drom.ru/moscow/bmw/x5/"
    sold_url = drom_url + "12345678.html"
    order_url = drom_url + "12345679.html"
    client = AsyncMock()
    client.complete_structured.side_effect = [
        json.dumps({"status": "ok", "urls": [sold_url, URL]}),
        json.dumps({"status": "ok", "urls": [order_url]}),
    ]
    drom = AsyncMock()
    drom.get_listing_by_url.side_effect = [
        CarListing(
            source="drom",
            external_id=url.rsplit("/", 1)[-1],
            source_url=url,
            brand="BMW",
            model="X5",
            price=1_000_000,
            currency="RUB",
            country="RU",
            extra={LISTING_IN_STOCK_FIELD: False},
        )
        for url in (sold_url, order_url)
    ]
    auto = AsyncMock()
    auto.get_listing_by_url.return_value = CarListing(
        source="auto_ru",
        external_id="1234567890-abcdef12",
        source_url=URL,
        brand="BMW",
        model="X5",
        price=1_000_000,
        currency="RUB",
        country="RU",
        city="Москва",
    )
    provider = CodexSearchProvider(client=client, auto_ru=auto, drom=drom)
    filters = CarSearchFilters(
        brand="BMW",
        model="X5",
        city="Москва",
        search_in_stock=True,
        search_no_damage=True,
        search_recent_days=14,
        search_max_mileage_km=10_000,
        year_from=2025,
    )
    assert [listing.source_url for listing in await provider.search(filters)] == [URL]
    drom.get_listing_by_url.assert_awaited_once_with(sold_url)
    assert await provider.search_additional(filters) == []
    assert drom.get_listing_by_url.await_args_list == [call(sold_url), call(order_url)]
    for request in client.complete_structured.await_args_list:
        prompt = request.args[0][0]["content"]
        auto_params = search_params(prompt, "https://auto.ru/")
        drom_params = search_params(prompt, "https://auto.drom.ru/moscow/bmw/x5/")
        assert drom_params["whereabouts[]"] == ["0"] and drom_params["unsold"] == ["1"]
        assert drom_params["damaged"] == ["2"] and drom_params["minyear"] == ["2025"]
        assert drom_params["maxprobeg"] == ["10000"]
        assert auto_params["in_stock"] == ["IN_STOCK"]
        assert auto_params["top_days"] == ["14"] and auto_params["year_from"] == ["2025"]
        assert auto_params["km_age_to"] == ["10000"]


@pytest.mark.asyncio
async def test_search_loads_and_deduplicates_verified_links() -> None:
    """Использует данные площадки и не загружает одинаковую ссылку дважды."""
    client = AsyncMock()
    client.complete_structured.return_value = json.dumps({"status": "ok", "urls": [URL, URL]})
    auto = AsyncMock()
    auto.get_listing_by_url.return_value = CarListing(
        source="auto_ru",
        external_id="1234567890-abcdef12",
        source_url=URL,
        brand="BMW",
        model="X5",
        price=1000000,
        currency="RUB",
        country="RU",
    )
    provider = CodexSearchProvider(client=client, auto_ru=auto, drom=AsyncMock())
    results = await provider.search(CarSearchFilters(brand="BMW", model="X5"))
    assert len(results) == 1
    assert await provider.get_listing(results[0].external_id) == results[0]
    auto.get_listing_by_url.assert_awaited_once_with(URL)


@pytest.mark.asyncio
async def test_search_rejects_unverified_results() -> None:
    """Не выдаёт недоступную карточку или постороннюю ссылку за результат поиска."""
    client = AsyncMock()
    auto = AsyncMock()
    auto.get_listing_by_url.side_effect = ProviderUnavailable("unavailable")
    provider = CodexSearchProvider(client=client, auto_ru=auto, drom=AsyncMock())
    client.complete_structured.return_value = json.dumps({"status": "ok", "urls": [URL]})
    with pytest.raises(ProviderUnavailable, match="не удалось получить данные карточки"):
        await provider.search(CarSearchFilters())
    client.complete_structured.return_value = json.dumps(
        {"status": "ok", "urls": ["https://example.com/car"]},
    )
    with pytest.raises(ProviderUnavailable, match="нет прямых ссылок"):
        await provider.search(CarSearchFilters())


@pytest.mark.asyncio
async def test_search_distinguishes_unavailable_and_empty() -> None:
    """Отличает отказ поиска от успешного поиска без результатов."""
    client = AsyncMock()
    provider = CodexSearchProvider(client=client, auto_ru=AsyncMock(), drom=AsyncMock())
    client.complete_structured.return_value = '{"status":"unavailable","urls":[]}'
    with pytest.raises(ProviderUnavailable, match="недоступности интернет-поиска"):
        await provider.search(CarSearchFilters())
    client.complete_structured.return_value = '{"status":"ok","urls":[]}'
    assert await provider.search(CarSearchFilters()) == []
    assert isinstance(get_provider("codex"), CodexSearchProvider)


@pytest.mark.asyncio
async def test_search_keeps_verified_card_for_later_matching() -> None:
    """Не исключает модель и округлённый объём до полного анализа карточки."""
    client = AsyncMock()
    client.complete_structured.return_value = json.dumps({"status": "ok", "urls": [URL]})
    auto = AsyncMock()
    auto.get_listing_by_url.return_value = CarListing(
        source="auto_ru",
        external_id="123",
        source_url=URL,
        brand="Porsche",
        model="Cayenne",
        title="Cayenne Coupe III",
        price=1000000,
        currency="RUB",
        country="RU",
        engine_volume_cm3=2995,
    )
    provider = CodexSearchProvider(client=client, auto_ru=auto, drom=AsyncMock())
    filters = CarSearchFilters(
        brand="Porsche",
        model="Cayenne Coupe III",
        engine_volume_cm3=3000,
        search_request="с НДС, не черный салон",
    )
    assert len(await provider.search(filters)) == 1
    prompt = client.complete_structured.await_args.args[0][0]["content"]
    assert "с НДС, не черный салон" in prompt


def two_searches(
    cities: tuple[str | None, str | None] = (None, None),
) -> tuple[CodexSearchProvider, AsyncMock, AsyncMock, str]:
    """Готовит повторную выдачу с исходной ссылкой и одной новой машиной."""
    other_url = URL.replace("abcdef12", "abcdef13")
    client = AsyncMock()
    client.complete_structured.side_effect = [
        json.dumps({"status": "ok", "urls": [URL]}),
        json.dumps({"status": "ok", "urls": [URL, other_url]}),
    ]
    auto = AsyncMock()
    auto.get_listing_by_url.side_effect = [
        CarListing(
            source="auto_ru",
            external_id=url.split("/")[-2],
            source_url=url,
            brand="BMW",
            model="X5",
            price=price,
            currency="RUB",
            country="RU",
            city=city,
        )
        for url, city, price in ((URL, cities[0], 1_000_000), (other_url, cities[1], 2_000_000))
    ]
    provider = CodexSearchProvider(client=client, auto_ru=auto, drom=AsyncMock())
    return provider, client, auto, other_url


@pytest.mark.asyncio
async def test_search_expands_sparse_results_for_required_evidence() -> None:
    """Проверяет дополнительные ссылки, сохраняя исходные варианты без дублей."""
    provider, client, auto, other_url = two_searches()
    results = await provider.search(CarSearchFilters(brand="BMW", model="X5", vat_required=True))
    assert [listing.source_url for listing in results] == [URL, other_url]
    assert auto.get_listing_by_url.await_count == 2
    assert URL in client.complete_structured.await_args.args[0][0]["content"]


@pytest.mark.asyncio
async def test_search_retries_when_cards_have_no_requested_city() -> None:
    """Повторяет поиск по городу после проверки карточек и ставит точное совпадение первым."""
    provider, client, auto, other_url = two_searches(("Мытищи", "г. Москва"))
    filters = CarSearchFilters(brand="BMW", model="X5", city="Москва или СПб", sort_by_price=True)
    results = await provider.search(filters)
    assert [listing.source_url for listing in results] == [other_url, URL]
    assert auto.get_listing_by_url.await_count == 2
    for request in client.complete_structured.await_args_list:
        prompt = request.args[0][0]["content"]
        assert "https://auto.ru/moskva/cars/bmw/x5/all/" in prompt
        assert "https://auto.drom.ru/spb/bmw/x5/" in prompt
    assert URL in client.complete_structured.await_args.args[0][0]["content"]


@pytest.mark.asyncio
async def test_supplemental_search_checks_only_new_urls() -> None:
    """Догружает новую карточку, сохраняя карточку из исходного поиска."""
    provider, client, auto, other_url = two_searches()
    filters = CarSearchFilters(brand="BMW", model="X5")
    (original,) = await provider.search(filters)
    (added,) = await provider.search_additional(
        filters.model_copy(update={"excluded_interior_colors": ["black"]}),
    )
    assert added.source_url == other_url
    assert await provider.get_listing(original.external_id) == original
    assert auto.get_listing_by_url.await_count == 2
