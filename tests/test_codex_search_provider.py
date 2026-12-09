"""Проверки поиска Codex и обязательной проверки найденных карточек."""

import json
from unittest.mock import AsyncMock

import pytest
from app.domain.schemas import CarListing, CarSearchFilters
from app.providers.base import ProviderUnavailable
from app.providers.codex_search import CodexSearchProvider
from app.providers.registry import get_provider

URL = "https://auto.ru/cars/used/sale/bmw/x5/1234567890-abcdef12/"


@pytest.mark.asyncio
async def test_search_loads_and_deduplicates_verified_links() -> None:
    """Использует данные площадки и не загружает одинаковую ссылку дважды."""
    client = AsyncMock()
    client.complete_structured.return_value = json.dumps({"status": "ok", "urls": [URL, URL]})
    auto = AsyncMock()
    auto.get_listing_by_url.return_value = CarListing(
        source="auto_ru", external_id="1234567890-abcdef12", source_url=URL,
        brand="BMW", model="X5", price=1000000, currency="RUB", country="RU",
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
    with pytest.raises(ProviderUnavailable):
        await provider.search(CarSearchFilters())
    client.complete_structured.return_value = json.dumps(
        {"status": "ok", "urls": ["https://example.com/car"]},
    )
    with pytest.raises(ProviderUnavailable):
        await provider.search(CarSearchFilters())


@pytest.mark.asyncio
async def test_search_distinguishes_unavailable_and_empty() -> None:
    """Отличает отказ поиска от успешного поиска без результатов."""
    client = AsyncMock()
    provider = CodexSearchProvider(client=client, auto_ru=AsyncMock(), drom=AsyncMock())
    client.complete_structured.return_value = '{"status":"unavailable","urls":[]}'
    with pytest.raises(ProviderUnavailable):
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
        source="auto_ru", external_id="123", source_url=URL, brand="Porsche", model="Cayenne",
        title="Cayenne Coupe III", price=1000000, currency="RUB", country="RU",
        engine_volume_cm3=2995,
    )
    provider = CodexSearchProvider(client=client, auto_ru=auto, drom=AsyncMock())
    filters = CarSearchFilters(
        brand="Porsche", model="Cayenne Coupe III", engine_volume_cm3=3000,
        search_request="с НДС, не черный салон",
    )
    assert len(await provider.search(filters)) == 1
    prompt = client.complete_structured.await_args.args[0][0]["content"]
    assert "с НДС, не черный салон" in prompt


@pytest.mark.asyncio
async def test_search_expands_sparse_results_for_required_evidence() -> None:
    """Проверяет дополнительные ссылки, сохраняя исходные варианты без дублей."""
    other_url = URL.replace("abcdef12", "abcdef13")
    client = AsyncMock()
    client.complete_structured.side_effect = [
        json.dumps({"status": "ok", "urls": [URL]}),
        json.dumps({"status": "ok", "urls": [URL, other_url]}),
    ]
    auto = AsyncMock()
    auto.get_listing_by_url.side_effect = [
        CarListing(
            source="auto_ru", external_id=url.split("/")[-2], source_url=url,
            brand="BMW", model="X5", price=1000000, currency="RUB", country="RU",
        )
        for url in (URL, other_url)
    ]
    provider = CodexSearchProvider(client=client, auto_ru=auto, drom=AsyncMock())
    results = await provider.search(CarSearchFilters(brand="BMW", model="X5", vat_required=True))
    assert [listing.source_url for listing in results] == [URL, other_url]
    assert auto.get_listing_by_url.await_count == 2
    assert URL in client.complete_structured.await_args.args[0][0]["content"]


@pytest.mark.asyncio
async def test_search_retries_when_cards_have_no_requested_city() -> None:
    """Повторяет поиск по городу после проверки карточек и ставит точное совпадение первым."""
    other_url = URL.replace("abcdef12", "abcdef13")
    client = AsyncMock()
    client.complete_structured.side_effect = [
        json.dumps({"status": "ok", "urls": [URL]}),
        json.dumps({"status": "ok", "urls": [URL, other_url]}),
    ]
    auto = AsyncMock()
    auto.get_listing_by_url.side_effect = [
        CarListing(
            source="auto_ru", external_id=url.split("/")[-2], source_url=url,
            brand="BMW", model="X5", price=price, currency="RUB", country="RU", city=city,
        )
        for url, city, price in ((URL, "Мытищи", 1_000_000), (other_url, "г. Москва", 2_000_000))
    ]
    provider = CodexSearchProvider(client=client, auto_ru=auto, drom=AsyncMock())
    filters = CarSearchFilters(brand="BMW", model="X5", city="Москва или СПб", sort_by_price=True)
    results = await provider.search(filters)
    assert [listing.source_url for listing in results] == [other_url, URL]
    assert auto.get_listing_by_url.await_count == 2
    for call in client.complete_structured.await_args_list:
        prompt = call.args[0][0]["content"]
        assert "https://auto.ru/moskva/cars/all/" in prompt
        assert "https://auto.drom.ru/spb/" in prompt
        assert "Проверь город продажи в самой карточке" in prompt
    assert URL in client.complete_structured.await_args.args[0][0]["content"]


@pytest.mark.asyncio
async def test_supplemental_search_checks_only_new_urls() -> None:
    """Догружает новую карточку, сохраняя карточку из исходного поиска."""
    other_url = URL.replace("abcdef12", "abcdef13")
    client = AsyncMock()
    client.complete_structured.side_effect = [
        json.dumps({"status": "ok", "urls": [URL]}),
        json.dumps({"status": "ok", "urls": [URL, other_url]}),
    ]
    auto = AsyncMock()
    auto.get_listing_by_url.side_effect = [
        CarListing(
            source="auto_ru", external_id=url.split("/")[-2], source_url=url,
            brand="BMW", model="X5", price=1000000, currency="RUB", country="RU",
        )
        for url in (URL, other_url)
    ]
    provider = CodexSearchProvider(client=client, auto_ru=auto, drom=AsyncMock())
    filters = CarSearchFilters(brand="BMW", model="X5")
    original, = await provider.search(filters)
    added, = await provider.search_additional(
        filters.model_copy(update={"excluded_interior_colors": ["black"]}),
    )
    assert added.source_url == other_url
    assert await provider.get_listing(original.external_id) == original
    assert auto.get_listing_by_url.await_count == 2
