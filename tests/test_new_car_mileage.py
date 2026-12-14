from datetime import datetime
from decimal import Decimal
from urllib.parse import parse_qs

import httpx
import pytest
from app.core.config import Settings
from app.domain.schemas import CarListing, CarSearchFilters
from app.providers.auto_ru import AutoRuProvider
from app.providers.drom import DromProvider
from app.services.leasing_selection import apply_new_car_mileage_limit, score_listing
from app.services.leasing_workflow import prepare_offer


@pytest.mark.parametrize(
    "mileage,condition,eligible",
    [
        (0, "new", True),
        (15, "used", True),
        (100, "used", True),
        (100, None, True),
        (10_000, "new", True),
        (10_001, "used", False),
        (None, "new", True),
        (None, "used", True),
        (None, None, True),
    ],
)
def test_new_condition_accepts_at_most_10000_km(mileage, condition, eligible):
    listing = CarListing(
        source="test",
        external_id="1",
        brand="Audi",
        model="A8",
        price=100,
        year=datetime.now().year,
        currency="RUB",
        country="RU",
        mileage_km=mileage,
        extra={"vehicle_condition": condition},
    )
    filters = apply_new_car_mileage_limit(CarSearchFilters(vehicle_condition="new"))
    assert (score_listing(listing, filters) is not None) is eligible


def test_explicit_tighter_mileage_limit_is_preserved():
    assert (
        apply_new_car_mileage_limit(CarSearchFilters(vehicle_condition="new")).max_mileage_km
        == 10_000
    )
    assert (
        apply_new_car_mileage_limit(
            CarSearchFilters(vehicle_condition="new", max_mileage_km=15)
        ).max_mileage_km
        == 15
    )
    assert (
        apply_new_car_mileage_limit(
            CarSearchFilters(vehicle_condition="new", max_mileage_km=20_000)
        ).max_mileage_km
        == 10_000
    )
    assert (
        apply_new_car_mileage_limit(CarSearchFilters(vehicle_condition="used")).max_mileage_km
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,key", [(AutoRuProvider, "km_age_to"), (DromProvider, "maxprobeg")]
)
async def test_marketplace_receives_maximum_mileage(provider, key, monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<html></html>")

    monkeypatch.setattr(provider, "_parse_listings", lambda *args, **kwargs: [])
    await provider(transport=httpx.MockTransport(handler)).search(
        CarSearchFilters(search_max_mileage_km=100, year_from=2025, year_to=2025)
    )
    assert parse_qs(requests[-1].url.query.decode())[key] == ["100"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("offline_engine_catalog")
async def test_workflow_searches_all_conditions_and_accepts_low_mileage_used_car(monkeypatch):
    async def extract(text, client):
        return CarSearchFilters(brand="Audi", model="A8", vehicle_condition="new")

    listing = CarListing(
        source="auto_ru",
        external_id="1",
        brand="Audi",
        model="A8",
        price=100,
        year=datetime.now().year,
        currency="RUB",
        country="RU",
        mileage_km=100,
        photos=["https://example.com/a.jpg"],
        equipment=["Климат-контроль"],
        extra={"vehicle_condition": "used"},
    )

    class Provider:
        async def search(self, filters):
            assert filters.vehicle_condition is None and filters.search_max_mileage_km == 10_000
            return [listing]

        async def get_listing(self, listing_id):
            return listing

    async def review(urls, client):
        return [b"photo"]

    async def run_inline(func, *args):
        return func(*args)

    def render(candidate, *args):
        assert candidate.listing.extra["vehicle_condition"] == "used"
        assert candidate.listing.extra["considered_new_by_mileage"] is True
        return b"pdf"

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda name: Provider())
    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)
    monkeypatch.setattr("app.services.leasing_workflow.render_offer", render)
    monkeypatch.setattr("app.services.leasing_workflow.asyncio.to_thread", run_inline)
    offer = await prepare_offer(
        "текст", Settings(enabled_providers="auto_ru"), Decimal(".22"), Decimal(0)
    )
    assert offer is not None and offer.pdf == b"pdf"


@pytest.mark.asyncio
@pytest.mark.usefixtures("offline_engine_catalog")
async def test_workflow_accepts_car_with_unknown_mileage_without_new_label(monkeypatch):
    async def extract(text, client):
        return CarSearchFilters(brand="Audi", model="A8", vehicle_condition="new")

    listing = CarListing(
        source="auto_ru",
        external_id="1",
        brand="Audi",
        model="A8",
        price=100,
        year=datetime.now().year,
        currency="RUB",
        country="RU",
        mileage_km=None,
        photos=["https://example.com/a.jpg"],
        equipment=["Климат-контроль"],
    )

    class Provider:
        async def search(self, filters):
            assert filters.search_max_mileage_km == 10_000
            return [listing]

        async def get_listing(self, listing_id):
            return listing

    async def review(urls, client):
        return [b"photo"]

    async def run_inline(func, *args):
        return func(*args)

    def render(candidate, *args):
        assert candidate.listing.mileage_km is None
        assert "considered_new_by_mileage" not in candidate.listing.extra
        return b"pdf"

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda name: Provider())
    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)
    monkeypatch.setattr("app.services.leasing_workflow.render_offer", render)
    monkeypatch.setattr("app.services.leasing_workflow.asyncio.to_thread", run_inline)
    offer = await prepare_offer(
        "текст", Settings(enabled_providers="auto_ru"), Decimal(".22"), Decimal(0)
    )
    assert offer is not None and offer.pdf == b"pdf"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,damage_key,damage_value",
    [
        (AutoRuProvider, "resolution_filter", "is_accidents_ok"),
        (DromProvider, "damaged", "2"),
    ],
)
async def test_damage_filter_is_sent_with_year_and_mileage(
    provider,
    damage_key,
    damage_value,
    monkeypatch,
):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<html></html>")

    monkeypatch.setattr(provider, "_parse_listings", lambda *args, **kwargs: [])
    await provider(transport=httpx.MockTransport(handler)).search(
        CarSearchFilters(
            search_no_damage=True,
            search_in_stock=True,
            year_from=2026,
            year_to=2026,
            search_max_mileage_km=10_000,
        )
    )
    query = parse_qs(requests[-1].url.query.decode())
    assert query[damage_key] == [damage_value]
    assert query["in_stock" if provider is AutoRuProvider else "whereabouts[]"] == [
        "IN_STOCK" if provider is AutoRuProvider else "0"
    ]
    assert query["year_from" if provider is AutoRuProvider else "minyear"] == ["2026"]
    assert query["km_age_to" if provider is AutoRuProvider else "maxprobeg"] == ["10000"]


@pytest.mark.asyncio
async def test_drom_damage_filter_is_preserved_for_exact_year(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<html></html>")

    monkeypatch.setattr(DromProvider, "_parse_listings", lambda *args, **kwargs: [])
    await DromProvider(transport=httpx.MockTransport(handler)).search(
        CarSearchFilters(search_no_damage=True, year_from=2026, year_to=2026)
    )
    query = parse_qs(requests[-1].url.query.decode())
    assert query["damaged"] == ["2"]
    assert query["minyear"] == query["maxyear"] == ["2026"]


@pytest.mark.asyncio
async def test_drom_availability_filter_is_preserved_for_exact_year(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<html></html>")

    monkeypatch.setattr(DromProvider, "_parse_listings", lambda *args, **kwargs: [])
    await DromProvider(transport=httpx.MockTransport(handler)).search(
        CarSearchFilters(search_in_stock=True, year_from=2026, year_to=2026)
    )
    query = parse_qs(requests[-1].url.query.decode())
    assert query["whereabouts[]"] == ["0"]
    assert query["unsold"] == ["1"]
    assert query["minyear"] == query["maxyear"] == ["2026"]
