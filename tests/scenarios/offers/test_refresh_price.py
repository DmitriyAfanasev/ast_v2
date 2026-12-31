import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from app.core.config import Settings
from app.domain.offer_calculation import VatStatus
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.contracts import NoPreparedOffer, PreparedOffer
from app.offers.ports import OfferAdapters
from app.services.offer_workflow import prepare_offer
from support.offers import FIXED_MARKUP, NO_MARKUP

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


@pytest.mark.parametrize(
    ("updated_price", "expected_total"),
    [(14_749_999, 14_949_999), (14_750_000, None), (15_000_000, None)],
)
async def test_budget_limit_after_price_refresh(
    adapters: OfferAdapters,
    fortuner: CarListing,
    updated_price: int,
    expected_total: int | None,
) -> None:
    """Запрещает даже резервное КП при росте цены с наценкой до 115% бюджета."""
    filters = CarSearchFilters(
        brand="Toyota",
        model="Fortuner",
        year_from=2026,
        budget_rub=13_000_000,
    )
    updated = fortuner.model_copy(update={"price": Decimal(updated_price)})
    provider = AsyncMock()
    provider.search.return_value = [fortuner]
    provider.get_listing.side_effect = [fortuner, updated]
    adapters.review = AsyncMock(return_value=[b"cover"])
    adapters.render = lambda *args: b"pdf"
    ready: list[PreparedOffer] = []
    operation = prepare_offer(
        filters,
        Settings(enabled_providers="auto_ru"),
        Decimal(0),
        FIXED_MARKUP,
        provider_factory=lambda _: provider,
        on_prepared=ready.append,
        adapters=adapters,
    )
    if expected_total is None:
        with pytest.raises(NoPreparedOffer, match="выше бюджета на 15%"):
            await operation
        assert not ready
    else:
        offer = await operation
        assert offer and offer.price_rub == expected_total
        assert ready[-1].price_rub == expected_total


@pytest.mark.parametrize(
    ("change", "winner", "total"),
    [
        ("rise", 5, b"1281000.00"),
        ("fall", 5, b"976000.00"),
        ("vat", 5, b"1050000.00"),
        ("vat", 15, b"1150000.00"),
        ("expensive", 0, b"1220000.00"),
    ],
)
async def test_cheapest_after_refresh_can_be_in_next_batch(
    change: str,
    winner: int,
    total: bytes,
    adapters: OfferAdapters,
    fortuner: CarListing,
) -> None:
    """Учитывает изменение цены или НДС у машин за пределами первой пятёрки."""
    filters = CarSearchFilters(brand="Toyota", model="Fortuner", year_from=2026, trim="Luxury")
    offers = {
        str(i): fortuner.model_copy(
            update={
                "external_id": str(i),
                "source_url": f"https://example.com/{i}",
                "price": Decimal(1_000_000 + i * 10_000),
                "photos": [f"https://example.com/{i}.jpg"],
            },
        )
        for i in range(16 if change == "expensive" else winner + 1)
    }
    seen: set[str] = set()

    async def detail(key: str) -> CarListing:
        """Меняет предложение только при независимой проверке перед выбором."""
        if key in seen:
            if change == "rise" and key != "5":
                return offers[key].model_copy(update={"price": Decimal(2_000_000)})
            if change == "fall" and key in {"0", "5"}:
                price = 1_005_000 if key == "0" else 800_000
                return offers[key].model_copy(update={"price": Decimal(price)})
            if change == "vat" and key == str(winner):
                return offers[key].model_copy(
                    update={"description_original": "Цена с НДС"},
                )
        seen.add(key)
        return offers[key]

    analyzed: set[str] = set()

    async def analyze(car: CarListing, client: object) -> tuple[CarListing, VatStatus]:
        """Оставляет исходные данные без обращения к модели."""
        analyzed.add(car.external_id)
        return car, VatStatus.UNKNOWN

    provider = AsyncMock()
    provider.search.side_effect = [[], [], list(offers.values())]
    provider.get_listing.side_effect = detail
    adapters.extract = AsyncMock(return_value=filters)
    adapters.analyze = analyze
    review = AsyncMock(return_value=[b"cover"])
    adapters.review = review
    adapters.render = lambda car, total, photos: str(total).encode()
    ready: list[PreparedOffer] = []
    offer = await prepare_offer(
        "Fortuner Luxury",
        Settings(enabled_providers="auto_ru"),
        Decimal("0.22"),
        NO_MARKUP,
        provider_factory=lambda name: provider,
        on_prepared=ready.append,
        adapters=adapters,
    )
    assert offer and offer.listing_url == f"https://example.com/{winner}"
    assert ready[-1] == offer
    assert offer.pdf == total
    if change == "expensive":
        assert "15" in seen and "15" not in analyzed
        assert all(call.args[0] != offers["15"].photos for call in review.await_args_list)


async def test_all_prices_arrive_before_details_and_drom_refreshes_once(
    adapters: OfferAdapters,
    fortuner: CarListing,
) -> None:
    """Ждёт цены всех площадок и обновляет уже подробный Дром перед КП."""
    search_done = asyncio.Event()
    auto = AsyncMock()
    auto.search.return_value = [fortuner]
    drom = AsyncMock()
    lower = fortuner.model_copy(
        update={
            "source": "drom",
            "price": Decimal(1000000),
            "source_url": "https://example.com/drom",
            "photos": ["https://example.com/previous.jpg"],
            "extra": {"details_fetched_at": datetime.now(UTC).isoformat()},
        },
    )

    async def auto_detail(key: str) -> CarListing:
        """Проверяет, что цены Дрома уже доступны перед загрузкой карточек."""
        assert search_done.is_set()
        return fortuner

    async def drom_search(filters: CarSearchFilters) -> list[CarListing]:
        """Отмечает завершение выдачи Дрома для общего отбора по цене."""
        await asyncio.sleep(0.01)
        search_done.set()
        return [lower]

    async def analyze(car: CarListing, client: object) -> tuple[CarListing, VatStatus]:
        """Не изменяет загруженную карточку."""
        return car, VatStatus.UNKNOWN

    auto.get_listing.side_effect = auto_detail
    drom.search.side_effect = drom_search
    drom.get_listing.return_value = lower.model_copy(
        update={
            "price": Decimal(1100000),
            "photos": ["https://example.com/current.jpg"],
            "extra": {},
        },
    )
    filters = CarSearchFilters(brand="Toyota", model="Fortuner", year_from=2026)
    adapters.extract = AsyncMock(return_value=filters)
    adapters.analyze = analyze
    reviewed: list[str] = []

    async def review(urls: list[str], client: object) -> list[bytes]:
        """Фиксирует проверенные галереи после обновления цены и фотографий."""
        reviewed.extend(urls)
        return [urls[0].encode()]

    adapters.review = review
    adapters.render = lambda car, total, photos: str(total).encode() + b" " + photos[0]
    async with asyncio.timeout(3):
        offer = await prepare_offer(
            "Fortuner",
            Settings(enabled_providers="auto_ru,drom"),
            Decimal(0),
            NO_MARKUP,
            provider_factory={"auto_ru": auto, "drom": drom}.__getitem__,
            adapters=adapters,
        )
    assert offer and offer.listing_url == lower.source_url
    assert offer.pdf == b"1100000.00 https://example.com/current.jpg"
    assert drom.get_listing.await_count == 1
    assert reviewed == ["https://example.com/current.jpg"]
