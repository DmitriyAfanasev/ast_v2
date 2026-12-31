import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from app.core.config import Settings
from app.domain.offer_calculation import VatStatus
from app.domain.photo_colors import PhotoColorRequirements
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.cards.collection import CardCollection
from app.offers.diagnostics.report import OfferDiagnostics
from app.offers.ports import OfferAdapters
from app.offers.search.contracts import Provider as SearchProvider
from app.services.offer_workflow import prepare_offer
from app.services.photo_review import ReviewedPhotos
from support.offers import NO_MARKUP

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


async def test_offer_loads_unique_batches_across_search_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Вся выдача загружается партиями по 15 без дублей при расширении поиска."""
    filters = CarSearchFilters(brand="Zeekr", model="8X", year_from=2026)
    providers = {}
    for source, offset in (("auto_ru", 0), ("drom", 50_000)):
        listings = [
            CarListing(
                source=source,
                external_id=str(index),
                brand="Zeekr",
                model="8X",
                price=Decimal(7_000_000 + index * 100_000 + offset),
                currency="RUB",
                country="RU",
                year=2026,
            )
            for index in range(20)
        ]
        provider = AsyncMock()
        provider.search.return_value = listings
        provider.get_listing.side_effect = {car.external_id: car for car in listings}.__getitem__
        providers[source] = provider
    monkeypatch.setattr(
        "app.offers.scenarios.extract_requests.ExtractVehicleRequests.filters", AsyncMock(return_value=filters)
    )
    checkpoints: list[int] = []

    async def no_offer(*args: object) -> None:
        """Фиксирует число загруженных карточек между попытками подготовки КП."""
        checkpoints.append(sum(provider.get_listing.await_count for provider in providers.values()))

    monkeypatch.setattr("app.services.offer_workflow.prepare_from_results", no_offer)
    diagnostics = OfferDiagnostics()
    offer = await prepare_offer(
        "Zeekr 8X",
        Settings(enabled_providers="auto_ru,drom"),
        Decimal(0),
        NO_MARKUP,
        provider_factory=providers.__getitem__,
        diagnostics=diagnostics,
    )
    assert offer is None
    assert diagnostics.search_results() == {
        "auto_ru": {"count": 20, "failure": None},
        "drom": {"count": 20, "failure": None},
    }
    assert checkpoints[:3] == [15, 30, 40]
    assert checkpoints[-1] == 40
    for provider in providers.values():
        assert {call.args[0] for call in provider.get_listing.await_args_list} == {
            str(index) for index in range(20)
        }
    assert all(provider.search.await_count > 1 for provider in providers.values())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("interior_text", "photo_color", "selected"),
    [
        ("Салон: бежевый", "beige", 5),
        ("Салон: бежевый", None, None),
        ("Салон: бежевый", "red", None),
        ("", "beige", 5),
        ("", "red", None),
        ("", None, 6),
        ("Салон: красный", "beige", None),
    ],
)
async def test_offer_checks_next_batch_and_verifies_interior(
    adapters: OfferAdapters,
    interior_text: str,
    photo_color: str | None,
    selected: int | None,
) -> None:
    """Готовит КП по шестой карточке только с разрешённым цветом салона."""
    listings = [
        CarListing(
            source="auto_ru",
            external_id=str(index),
            brand="Porsche",
            model="Cayenne",
            year=2025,
            price=10_000_000 + index,
            currency="RUB",
            country="RU",
            description_original=interior_text if index == 5 else "Цена с НДС\nСалон: чёрный",
            equipment=["Подогрев сидений"],
            source_url=f"https://example.com/{index}",
            photos=["https://example.com/photo.jpg"] if index == 5 else [],
        )
        for index in range(6)
    ]
    if selected == 6:
        listings.append(
            listings[5].model_copy(
                update={
                    "external_id": "6",
                    "source_url": "https://example.com/6",
                    "description_original": "Салон: бежевый",
                    "photos": ["https://example.com/6.jpg"],
                }
            )
        )

    class Provider:
        """Возвращает найденные карточки как источник Codex."""

        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            """Возвращает шесть карточек в порядке цены."""
            assert filters.search_in_stock and filters.search_no_damage
            return listings[:6]

        async def search_additional(self, filters: CarSearchFilters) -> list[CarListing]:
            """Возвращает седьмую карточку после исчерпания исходной выдачи."""
            assert filters.search_in_stock and filters.search_no_damage
            return listings[6:]

        async def get_listing(self, listing_id: str) -> CarListing:
            """Возвращает карточку по идентификатору."""
            return listings[int(listing_id)]

    async def extract(text: str, client: object) -> CarSearchFilters:
        """Задаёт обязательные условия сделки и цвета салона."""
        return CarSearchFilters(
            brand="Porsche",
            model="Cayenne",
            year_from=2025,
            vat_required=True,
            excluded_interior_colors=["black", "red"],
        )

    async def analyze(listing: CarListing, client: object) -> tuple[CarListing, VatStatus]:
        """Возвращает сведения карточки без вызова модели."""
        return listing, VatStatus.INCLUDED

    async def review(
        urls: list[str],
        client: object,
        *,
        colors: PhotoColorRequirements,
    ) -> ReviewedPhotos:
        """Возвращает обложку и результат проверки обивки на снимках."""
        assert colors.interior.excluded == ("black", "red")
        if urls == ["https://example.com/6.jpg"]:
            return ReviewedPhotos([b"photo"], verified_interior_color="beige")
        assert urls == ["https://example.com/photo.jpg"]
        return ReviewedPhotos([b"photo"], verified_interior_color=photo_color)

    adapters.extract = extract
    adapters.provider = lambda name: Provider()
    adapters.analyze = analyze
    adapters.review = review
    adapters.render = lambda candidate, total, images: str(total).encode()
    diagnostics = OfferDiagnostics()
    result = await prepare_offer(
        "Заявка на Porsche",
        Settings(enabled_providers="codex"),
        Decimal("0.22"),
        NO_MARKUP,
        diagnostics=diagnostics,
        adapters=adapters,
    )
    if selected is not None:
        assert result is not None
        assert result.listing_url == f"https://example.com/{selected}"
        assert result.pdf == b"12200006.10"
    else:
        assert result is None
    if photo_color == "red":
        assert "Авто.ру № 5" in diagnostics.summary()
        assert "По фотографиям салон запрещённого цвета (красный)." in diagnostics.summary()


async def test_failed_card_drains_other_reads_before_browser_closes() -> None:
    """При сбое чтения соседняя карточка освобождает страницу до закрытия браузера."""
    started = asyncio.Event()
    events: list[str] = []

    @asynccontextmanager
    async def browser(provider: SearchProvider) -> AsyncIterator[None]:
        """Отмечает конец доступности общего браузера."""
        try:
            yield
        finally:
            events.append("browser closed")

    async def read(
        provider: SearchProvider,
        listing: CarListing,
        semaphore: asyncio.Semaphore,
        *,
        fresh_only: bool = False,
    ) -> CarListing:
        """Моделирует исключение во время параллельного чтения второй карточки."""
        if listing.external_id == "1":
            await started.wait()
            raise RuntimeError("Ошибка страницы")
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            events.append("page released")
        return listing

    cars = [
        CarListing(
            source="drom",
            external_id=key,
            brand="BMW",
            model="X5",
            price=Decimal(1000000),
            currency="RUB",
            country="RU",
        )
        for key in ("1", "2")
    ]
    cards = CardCollection(read, browser)
    async with asyncio.timeout(2):
        with pytest.raises(RuntimeError, match="Ошибка страницы"):
            await cards.fetch("drom", (AsyncMock(), cars), OfferDiagnostics(), asyncio.Semaphore(2))
    assert events == ["page released", "browser closed"]
