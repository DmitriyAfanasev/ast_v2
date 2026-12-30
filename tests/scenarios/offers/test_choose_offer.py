from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from app.core.config import Settings
from app.domain.offer_calculation import VatStatus
from app.domain.photo_colors import PhotoColorRequirements
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.ports import OfferAdapters
from app.services.offer_workflow import prepare_offer
from app.services.photo_review import ReviewedPhotos
from support.offers import FIXED_MARKUP, NO_MARKUP

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_cheapest", [False, True, "all", "timeout", "pdf"])
async def test_prepare_offer_selects_cheapest_across_all_candidates(
    adapters: OfferAdapters,
    missing_cheapest: bool | str,
) -> None:
    analyzed = []

    async def extract(text: str, client: object) -> CarSearchFilters:
        return CarSearchFilters(brand="Audi", model="A8", max_mileage_km=10000, color="black")

    class Provider:
        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            return [
                CarListing(
                    source="auto_ru",
                    external_id=str(i),
                    source_url=f"https://example.com/{i}",
                    brand="Audi",
                    model="A8",
                    mileage_km=5000,
                    price=900_000 if i == 5 else 1_000_000 + i * 1000,
                    currency="RUB",
                    country="RU",
                    color="black",
                    year=datetime.now().year,
                    engine_volume_cm3=2000,
                    power_hp=200,
                    fuel_type="petrol",
                    transmission="automatic",
                    description_original="Мощность 200 л.с.",
                    photos=[f"https://example.com/{i}/{n}.jpg" for n in range(4)],
                    equipment=["a", "b", "c"],
                )
                for i in range(6)
            ]

        async def get_listing(self, listing_id: str) -> CarListing:
            return (await self.search(CarSearchFilters()))[int(listing_id)]

    adapters.extract = extract
    adapters.provider = lambda name: Provider()

    async def analyze(listing, client):
        analyzed.append(listing.external_id)
        if listing.external_id == "0":
            raise RuntimeError("agent unavailable")
        return listing, VatStatus.UNKNOWN

    adapters.analyze = analyze

    async def review(
        urls: list[str],
        client: object,
        *,
        colors: PhotoColorRequirements | None = None,
    ) -> ReviewedPhotos:
        """Подтверждает кузов, сохраняя проверку резервной обложки."""
        if colors is not None:
            assert colors.body.allowed == ("black",)
        if missing_cheapest == "timeout" and "/5/" in urls[0]:
            raise TimeoutError
        if missing_cheapest == "all" or (missing_cheapest is True and "/5/" in urls[0]):
            return ReviewedPhotos([None, b"gallery"], verified_body_color="black")
        return ReviewedPhotos([b"fake"], verified_body_color="black")

    adapters.review = review

    adapters.render = lambda candidate, total, images: (
        b""
        if missing_cheapest == "pdf" and candidate.listing.external_id == "5"
        else f"{total}".encode()
    )

    async def run():
        return await prepare_offer(
            "Audi A8",
            Settings(enabled_providers="auto_ru").model_copy(
                update={"offer_gallery_timeout_seconds": 0.1},
            ),
            Decimal("0.22"),
            FIXED_MARKUP,
            adapters=adapters,
        )

    if missing_cheapest == "all":
        with pytest.raises(RuntimeError, match="проверенным основным фото"):
            await run()
        return
    pdf = await run()
    assert "5" in analyzed and len(analyzed) <= 7
    assert max(Counter(analyzed).values()) <= 2
    assert pdf is not None
    assert pdf.pdf == (b"1464000.00" if missing_cheapest else b"1342000.00")
    assert pdf.listing_url == (
        "https://example.com/0" if missing_cheapest else "https://example.com/5"
    )


@pytest.mark.asyncio
async def test_shortlist_uses_five_cheapest_across_sources_and_ignores_recency(
    adapters: OfferAdapters,
) -> None:
    """В пределах периода сравнивает пятёрки площадок по цене независимо от свежести."""
    now = datetime.now(UTC)
    analyzed = []

    async def extract(text, client):
        return CarSearchFilters(brand="Audi", model="A8", vehicle_condition="new")

    class Provider:
        def __init__(self, source):
            self.source = source

        async def search(self, filters):
            assert (
                filters.vehicle_condition is None
                and filters.search_max_mileage_km == 1_000
                and filters.sort_by_price
            )
            # Interleave prices so both sources appear among the five cheapest.
            base = 100 if self.source == "auto_ru" else 101
            return [
                CarListing(
                    source=self.source,
                    external_id=str(i),
                    brand="Audi",
                    model="A8",
                    year=now.year,
                    price=base + i * 2,
                    currency="RUB",
                    country="RU",
                    description_original="Авто",
                    # The most expensive Drom listing is the newest.
                    published_at=now
                    - timedelta(days=1 if self.source == "drom" and i == 5 else 12),
                    photos=["https://example.com/a.jpg"],
                    mileage_km=15,
                    equipment=["Климат-контроль"],
                    extra={"vehicle_condition": "new"},
                )
                for i in range(6)
            ]

        async def get_listing(self, listing_id):
            return (
                await self.search(
                    CarSearchFilters(sort_by_price=True, search_max_mileage_km=1_000),
                )
            )[int(listing_id)]

    async def analyze(listing, client):
        analyzed.append((listing.source, listing.external_id))
        return listing, VatStatus.UNKNOWN

    async def review(urls, client):
        return [b"photo"]

    adapters.extract = extract
    adapters.provider = Provider
    adapters.analyze = analyze
    adapters.review = review
    adapters.render = lambda candidate, total, images: candidate.listing.source.encode()
    offer = await prepare_offer(
        "текст",
        Settings(enabled_providers="auto_ru,drom"),
        Decimal("0.22"),
        NO_MARKUP,
        adapters=adapters,
    )
    assert offer is not None and offer.pdf == b"auto_ru"
    assert len(analyzed) <= 11
    assert max(Counter(analyzed).values()) <= 2
    assert {source for source, _ in analyzed} == {"auto_ru", "drom"}
    assert ("drom", "5") not in analyzed
