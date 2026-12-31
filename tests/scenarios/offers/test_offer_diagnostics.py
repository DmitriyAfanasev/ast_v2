import logging
from datetime import datetime
from decimal import Decimal

import pytest
from app.core.config import Settings
from app.domain.markup import Markup
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.contracts import NoPreparedOffer
from app.offers.ports import OfferAdapters
from app.services.offer_workflow import prepare_offer
from app.services.photo_review import ReviewedPhotos
from support.offers import NO_MARKUP

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


@pytest.mark.asyncio
async def test_prepare_offer_logs_scores_and_rejection_reasons(
    adapters: OfferAdapters,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def extract(text: str, client: object) -> CarSearchFilters:
        return CarSearchFilters(brand="Audi", model="A8", color="black", budget_rub=302)

    class Provider:
        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            return [
                CarListing(
                    source="test",
                    external_id="wrong-color",
                    brand="Audi",
                    model="A8",
                    price=50,
                    currency="RUB",
                    country="RU",
                    year=datetime.now().year,
                    color="white",
                ),
                CarListing(
                    source="test",
                    external_id="over-budget",
                    brand="Audi",
                    model="A8",
                    price=200,
                    currency="RUB",
                    country="RU",
                    year=datetime.now().year,
                    color="black",
                ),
            ]

        async def get_listing(self, listing_id: str) -> CarListing:
            return next(
                item
                for item in await self.search(CarSearchFilters())
                if item.external_id == listing_id
            )

    adapters.extract = extract
    adapters.provider = lambda name: Provider()
    with caplog.at_level(logging.INFO, logger="app.services"):
        with pytest.raises(NoPreparedOffer, match="оснащение"):
            await prepare_offer(
                "Audi A8",
                Settings(enabled_providers="auto_ru"),
                Decimal("0.22"),
                Markup(Decimal(50), Decimal(0)),
                adapters=adapters,
            )
    assert "id=wrong-color" in caplog.text
    assert "rejected: ['color']" in caplog.text
    assert "id=over-budget" in caplog.text
    assert "score=0" in caplog.text
    assert "final_price=305.00 within_budget=False" in caplog.text
    assert "budget=302" not in caplog.text


@pytest.mark.asyncio
async def test_logs_detail_failures_and_photo_rejection_with_listing_context(
    adapters: OfferAdapters, caplog
):
    year = datetime.now().year
    listings = [
        CarListing(
            source="auto_ru",
            external_id="bad-detail",
            source_url="https://example.com/1",
            brand="Mazi",
            model="A8",
            price=100,
            currency="RUB",
            country="RU",
            year=year,
        ),
        CarListing(
            source="auto_ru",
            external_id="bad-photo",
            source_url="https://example.com/2",
            brand="Audi",
            model="A8",
            price=200,
            currency="RUB",
            country="RU",
            year=year,
            equipment=["Климат-контроль"],
        ),
    ]

    async def extract(text, client):
        return CarSearchFilters(brand="Audi", model="A8")

    class Provider:
        async def search(self, filters):
            return listings

        async def get_listing(self, listing_id):
            if listing_id == "bad-detail":
                raise TimeoutError()
            return listings[1]

    async def review(urls, client):
        return ReviewedPhotos([], diagnostics={"photo_urls": 0, "downloaded_unique": 0})

    adapters.extract = extract
    adapters.provider = lambda name: Provider()
    adapters.review = review
    with caplog.at_level(logging.INFO, logger="app.services"):
        with pytest.raises(RuntimeError, match="проверенным основным фото"):
            await prepare_offer(
                "text",
                Settings(enabled_providers="auto_ru"),
                Decimal("0.22"),
                NO_MARKUP,
                adapters=adapters,
            )
    assert (
        "id=bad-detail url=https://example.com/1 rejected: detail unavailable error=TimeoutError"
        in caplog.text
    )
    assert "id=bad-photo url=https://example.com/2 rejected: no verified front photo" in caplog.text
    assert "'downloaded_unique': 0" in caplog.text
    assert "listings filtered by the marketplace are not individually visible" in caplog.text
