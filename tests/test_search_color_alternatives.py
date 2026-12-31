from urllib.parse import parse_qs

import httpx
import pytest
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import color_alternatives
from app.llm.vehicle_request import extract_request
from app.offers.selection.ranking import score_listing
from app.providers.auto_ru import AutoRuProvider
from app.providers.drom import DromProvider


def test_required_colors_match_independently():
    filters = CarSearchFilters(color="чёрный или серый")
    listing = CarListing(
        source="test",
        external_id="1",
        brand="Lexus",
        model="RX",
        price=1,
        currency="RUB",
        country="RU",
    )
    assert color_alternatives(filters.color) == ["black", "grey"]
    for color in ("black", "grey"):
        assert score_listing(listing.model_copy(update={"color": color}), filters) is not None
    for color in ("silver", "green", None):
        assert score_listing(listing.model_copy(update={"color": color}), filters) is None


@pytest.mark.asyncio
async def test_optional_colors_remain_preferences():
    class Client:
        async def complete(self, messages):
            return '{"brand":"Ford","model":"F-150","preferences":"желательно синий или чёрный"}'

    filters = await extract_request("Ford F-150, желательно синий или чёрный", Client())
    assert filters.color is None
    assert "синий" in filters.preferences

    class MisclassifiedClient:
        async def complete(self, messages):
            return '{"brand":"Ford","model":"F-150","color":"синий или чёрный"}'

    corrected = await extract_request(
        "Ford F-150\nЦвет желательно синий или чёрный", MisclassifiedClient()
    )
    assert corrected.color is None
    assert "синий" in corrected.preferences and "чёрный" in corrected.preferences


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider, expected",
    [
        (AutoRuProvider, {"color": ["040001", "97948F"]}),
        (DromProvider, {"colorid[]": ["1", "4", "16"]}),
    ],
)
async def test_provider_sends_multiple_colors(provider, expected, monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<html></html>")

    monkeypatch.setattr(provider, "_parse_listings", lambda *args, **kwargs: [])
    await provider(transport=httpx.MockTransport(handler)).search(
        CarSearchFilters(search_colors=["black", "grey"])
    )
    params = parse_qs(requests[-1].url.query.decode())
    for key, values in expected.items():
        assert params[key] == values


@pytest.mark.asyncio
async def test_unknown_color_does_not_narrow_provider_search(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<html></html>")

    monkeypatch.setattr(AutoRuProvider, "_parse_listings", lambda *args, **kwargs: [])
    await AutoRuProvider(transport=httpx.MockTransport(handler)).search(
        CarSearchFilters(search_colors=["black", "violet"])
    )
    assert "color" not in parse_qs(requests[-1].url.query.decode())
