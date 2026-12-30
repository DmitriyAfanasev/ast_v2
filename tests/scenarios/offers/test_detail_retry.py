from datetime import datetime
from decimal import Decimal

import pytest
from app.core.config import Settings
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.ports import OfferAdapters
from app.providers.base import ProviderAccessRestricted, ProviderUnavailable
from app.services.offer_workflow import prepare_offer
from support.offers import NO_MARKUP

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_call", [1, 2])
@pytest.mark.parametrize(
    "error,expected_calls,success",
    [
        ("temporary", 3, True),
        ("restricted", 2, False),
    ],
)
async def test_listing_detail_retries_transient_failure(
    adapters: OfferAdapters,
    monkeypatch,
    error,
    expected_calls,
    success,
    failure_call,
):
    listing = CarListing(
        source="drom",
        external_id="1",
        brand="Mazda",
        model="CX-5",
        price=100,
        currency="RUB",
        country="RU",
        year=datetime.now().year,
        mileage_km=5,
        photos=["https://example.com/photo.jpg"],
        equipment=["Климат-контроль"],
    )
    calls = []

    async def extract(text, client):
        return CarSearchFilters(brand="Mazda", model="CX-5")

    class Provider:
        async def search(self, filters):
            return [listing]

        async def get_listing(self, listing_id):
            calls.append(listing_id)
            if len(calls) == failure_call:
                if error == "restricted":
                    raise ProviderAccessRestricted("challenge")
                raise ProviderUnavailable("temporary failure")
            return listing

    async def review(urls, client):
        return [b"photo"]

    async def no_wait(seconds):
        pass

    adapters.extract = extract
    adapters.provider = lambda name: Provider()
    adapters.review = review
    adapters.render = lambda *args: b"pdf"
    monkeypatch.setattr("app.services.offer_workflow.asyncio.sleep", no_wait)
    if success:
        offer = await prepare_offer(
            "text",
            Settings(enabled_providers="drom"),
            Decimal(0),
            NO_MARKUP,
            adapters=adapters,
        )
        assert offer is not None
    elif failure_call == 1:
        with pytest.raises(RuntimeError, match="не удалось загрузить их карточки"):
            await prepare_offer(
                "text", Settings(enabled_providers="drom"), Decimal(0), NO_MARKUP, adapters=adapters
            )
    else:
        with pytest.raises(RuntimeError):
            await prepare_offer(
                "text", Settings(enabled_providers="drom"), Decimal(0), NO_MARKUP, adapters=adapters
            )
    assert len(calls) == (1 if error == "restricted" and failure_call == 1 else expected_calls)
