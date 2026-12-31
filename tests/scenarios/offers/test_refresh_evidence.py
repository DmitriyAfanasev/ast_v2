from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from app.core.config import Settings
from app.domain.offer_calculation import VatStatus
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.contracts import NoPreparedOffer
from app.offers.ports import OfferAdapters
from app.services.offer_workflow import prepare_offer
from support.offers import NO_MARKUP

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


@pytest.mark.parametrize("removed", ["vat", "photos", "equipment"])
async def test_refresh_does_not_restore_missing_evidence(
    adapters: OfferAdapters,
    fortuner: CarListing,
    removed: str,
) -> None:
    """Старые сведения не подтверждают НДС, оснащение или обложку."""

    async def analyze(car: CarListing, client: object) -> tuple[CarListing, VatStatus]:
        """Оставляет признаки НДС и оснащение из проверяемой версии объявления."""
        return car, VatStatus.UNKNOWN

    adapters.analyze = analyze
    fortuner.description_original = "Цена с НДС"
    fresh = fortuner.model_copy(
        update={"description_original": ""} if removed == "vat" else {removed: []},
    )
    provider = AsyncMock()
    provider.search.return_value = [fortuner]
    provider.get_listing.side_effect = [fortuner, fresh]
    adapters.extract = AsyncMock(return_value=CarSearchFilters(year_from=2026))

    async def review(urls: list[str], client: object) -> list[bytes]:
        """Принимает только имеющееся фото."""
        return [b"ok"] if urls else []

    adapters.review = review
    adapters.render = lambda car, total, photos: str(total).encode()
    operation = prepare_offer(
        "Fortuner",
        Settings(enabled_providers="auto_ru"),
        Decimal("0.22"),
        NO_MARKUP,
        provider_factory=lambda name: provider,
        adapters=adapters,
    )
    if removed == "vat":
        offer = await operation
        assert offer and offer.pdf == b"14640000.00"
    else:
        reason = "оснащение" if removed == "equipment" else "фото"
        with pytest.raises(NoPreparedOffer, match=reason):
            await operation


async def test_updated_drom_card_reopens_previously_rejected_listing(
    adapters: OfferAdapters,
    fortuner: CarListing,
) -> None:
    """Смена комплектации и цены в подробной выдаче возвращает машину в подбор."""
    filters = CarSearchFilters(brand="Toyota", model="Fortuner", year_from=2026, trim="Luxury")
    fortuner.source = "drom"
    fortuner.extra["details_fetched_at"] = datetime.now(UTC).isoformat()
    fresh = fortuner.model_copy(
        update={
            "price": Decimal(800_000),
            "description_original": "Цена с НДС",
            "equipment": ["Камера"],
            "extra": {
                "attributes": {"Комплектация": "Luxury", "Продажа с НДС": "Да"},
                "details_fetched_at": datetime.now(UTC).isoformat(),
            },
        },
    )
    provider = AsyncMock()
    provider.search.side_effect = [[fortuner], [fresh], [], [], []]
    adapters.analyze = AsyncMock(return_value=(fresh, VatStatus.INCLUDED))
    provider.get_listing.return_value = fresh
    adapters.extract = AsyncMock(return_value=filters)
    adapters.review = AsyncMock(return_value=[b"cover"])
    adapters.render = lambda car, total, photos: f"{total} {car.listing.equipment[0]}".encode()
    offer = await prepare_offer(
        "Fortuner Luxury",
        Settings(enabled_providers="drom"),
        Decimal("0.22"),
        NO_MARKUP,
        provider_factory=lambda name: provider,
        adapters=adapters,
    )
    assert offer and offer.listing_url == fresh.source_url
    assert offer.pdf == "800000.00 Камера".encode()
    assert provider.search.await_count == 2
