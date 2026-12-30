import json
from datetime import UTC, datetime

import httpx
import pytest
from app.domain.schemas import CarSearchFilters
from app.parsers.drom import parse_drom_html
from app.providers.base import ProviderAccessRestricted, ProviderUnavailable
from app.providers.drom import DromProvider
from app.providers.registry import request_providers
from support.drom import SEARCH_SPECS, SPECS, URL, ld, vehicle


@pytest.mark.parametrize("encoding", ["windows-1251", "utf-8"])
async def test_provider_decodes_declared_charset_for_search_and_detail(encoding):
    def reply(request):
        # ensure_ascii=False keeps Cyrillic bytes, matching Drom's actual response.
        record = vehicle(color="черный", name="Toyota Camry — продажа")
        html = (
            '<script type="application/ld+json">'
            + json.dumps(record, ensure_ascii=False)
            + "</script>"
            + (SPECS if request.url.path.endswith(".html") else SEARCH_SPECS)
        )
        return httpx.Response(
            200,
            headers={"Content-Type": f"text/html; charset={encoding}"},
            content=html.encode(encoding),
        )

    provider = DromProvider(transport=httpx.MockTransport(reply))
    cars = await provider.search(CarSearchFilters(brand="Toyota", model="Camry"))
    assert len(cars) == 1
    assert cars[0].title == "Toyota Camry — продажа"
    assert (cars[0].color, cars[0].fuel_type, cars[0].transmission) == ("black", "hybrid", "cvt")
    detail = await provider.get_listing_by_url(URL)
    assert detail.extra["attributes"]["Владельцы"] == "1"
    assert detail.description_original.startswith("Сервисная история.")


@pytest.mark.parametrize(
    "status,html,error",
    [
        (403, "", ProviderAccessRestricted),
        (429, "", ProviderAccessRestricted),
        (302, "", ProviderUnavailable),
        (503, "", ProviderUnavailable),
        (200, "<title>Проверка безопасности</title>", ProviderAccessRestricted),
        (200, "<h1>Подтвердите, что вы не робот</h1>", ProviderAccessRestricted),
        (200, "<html>layout changed</html>", ProviderUnavailable),
    ],
)
async def test_provider_stops_on_errors_without_redirects_or_retries(status, html, error):
    calls = []

    def reply(request):
        calls.append(request)
        return httpx.Response(
            status,
            headers={"Content-Type": "text/html", "Location": "https://evil.example"},
            text=html,
        )

    with pytest.raises(error):
        await DromProvider(transport=httpx.MockTransport(reply)).search(CarSearchFilters())
    assert len(calls) == 1


@pytest.mark.parametrize("kind", ["timeout", "json", "oversize", "encoding"])
async def test_provider_reports_transport_and_payload_errors(kind):
    def reply(request):
        if kind == "timeout":
            raise httpx.ReadTimeout("simulated", request=request)
        if kind == "json":
            return httpx.Response(200, json={})
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html"},
            content=b"x" * 3_000_001 if kind == "oversize" else b"\xff",
        )

    with pytest.raises(ProviderUnavailable):
        await DromProvider(transport=httpx.MockTransport(reply)).search(CarSearchFilters())


def test_drom_publication_date_comes_from_listing_metadata_not_promotion_or_description():
    footer = "<div>Объявление 116283061 от 01.10.2026</div>"
    html = ld(vehicle()) + SPECS + footer
    html += '<div data-ftid="bulletin-description">Объявление 116283061 от 26.11.2026</div>'
    (car,) = parse_drom_html(html, page_url=URL)
    assert car.published_at == datetime(2026, 10, 1, tzinfo=UTC)
    (summary,) = parse_drom_html(
        ld(vehicle())
        + SEARCH_SPECS.replace(
            "</div></div>", '</div><div data-ftid="bull_date">сегодня</div></div>'
        )
    )
    assert summary.published_at is None
    assert summary.source_updated_at is not None


@pytest.mark.parametrize("limit,expected", [(1, ["116283062"]), (20, ["116283062", "116283061"])])
async def test_drom_search_reads_publication_dates_and_orders_newest_first(limit, expected):
    other_url = URL.replace("116283061", "116283062")
    old = vehicle()
    new = vehicle(offers=vehicle()["offers"] | {"url": other_url})

    def reply(request):
        if request.url.path.endswith("116283061.html"):
            html = ld(old) + "<div>Объявление 116283061 от 01.10.2026</div>"
        elif request.url.path.endswith("116283062.html"):
            html = ld(new) + "<div>Объявление 116283062 от 25.11.2026</div>"
        else:
            html = ld(old) + ld(new)
        return httpx.Response(200, headers={"Content-Type": "text/html"}, text=html)

    cars = await DromProvider(transport=httpx.MockTransport(reply)).search(
        CarSearchFilters(limit=limit)
    )
    assert [c.external_id for c in cars] == expected
    assert all(c.published_at is not None for c in cars)


async def test_drom_publication_reads_are_bounded_and_keep_unknowns_on_detail_failure():
    records = [
        vehicle(offers=vehicle()["offers"] | {"url": URL.replace("116283061", str(116283061 + i))})
        for i in range(10)
    ]
    calls = []

    def reply(request):
        calls.append(request)
        if request.url.path.endswith(".html"):
            return httpx.Response(503)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html"},
            text="".join(ld(record) for record in records),
        )

    cars = await DromProvider(transport=httpx.MockTransport(reply)).search(CarSearchFilters())
    assert len(calls) == 9  # One search + at most eight detail pages.
    assert len(cars) == 10 and all(c.published_at is None for c in cars)


async def test_drom_security_challenge_stops_publication_reads():
    records = [
        vehicle(offers=vehicle()["offers"] | {"url": URL.replace("116283061", str(116283061 + i))})
        for i in range(10)
    ]
    detail_calls = []

    def reply(request):
        if request.url.path.endswith(".html"):
            detail_calls.append(request)
            return httpx.Response(403)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html"},
            text="".join(ld(record) for record in records),
        )

    with pytest.raises(ProviderAccessRestricted):
        await DromProvider(transport=httpx.MockTransport(reply)).search(CarSearchFilters())
    assert len(detail_calls) <= 2


@pytest.mark.parametrize("restricted", [False, True])
async def test_later_page_failure_preserves_five_candidates_unless_access_restricted(restricted):
    cars = []
    for i in range(5):
        url = f"https://auto.drom.ru/novosibirsk/toyota/camry/11628306{i}.html"
        cars.append(
            vehicle(
                offers={"@type": "Offer", "url": url, "price": 4000000 + i, "priceCurrency": "RUB"}
            )
        )
    page = "".join(ld(car) for car in cars) + SEARCH_SPECS
    page += '<a href="/toyota/camry/page2/">2</a>'

    def reply(request):
        if "page2" in request.url.path:
            if restricted:
                return httpx.Response(403, headers={"Content-Type": "text/html"}, text="blocked")
            raise httpx.ReadTimeout("temporarily unavailable", request=request)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html"},
            text=page if not request.url.path.endswith(".html") else ld(cars[0]) + SPECS,
        )

    provider = DromProvider(transport=httpx.MockTransport(reply))
    filters = CarSearchFilters(brand="Toyota", model="Camry", year_from=2025, sort_by_price=True)
    if restricted:
        with pytest.raises(ProviderAccessRestricted):
            await provider.search(filters)
    else:
        found = await provider.search(filters)
        assert len(found) == 5
        assert [car.price for car in found] == sorted(car.price for car in found)


async def test_later_page_failure_with_insufficient_candidates_fails_search():
    page = ld(vehicle()) + SEARCH_SPECS + '<a href="/toyota/camry/page2/">2</a>'

    def reply(request):
        if "page2" in request.url.path:
            raise httpx.ReadTimeout("temporarily unavailable", request=request)
        return httpx.Response(200, headers={"Content-Type": "text/html"}, text=page)

    provider = DromProvider(transport=httpx.MockTransport(reply))
    with pytest.raises(ProviderUnavailable, match="ReadTimeout"):
        await provider.search(
            CarSearchFilters(brand="Toyota", model="Camry", year_from=2025, sort_by_price=True)
        )


async def test_drom_reuses_details_for_search_but_refreshes_before_offer() -> None:
    """Повтор выдачи не читает карточку, явная проверка перед выпуском получает новую цену."""
    reads = 0

    def reply(request: httpx.Request) -> httpx.Response:
        """Возвращает изменившуюся цену при втором чтении подробной страницы."""
        nonlocal reads
        detail = request.url.path.endswith(".html")
        reads += int(detail)
        body = ld(vehicle()) + (SPECS if detail else SEARCH_SPECS)
        if reads > 1:
            body = body.replace("4000000", "2100000")
        return httpx.Response(200, headers={"content-type": "text/html"}, text=body)

    factory = request_providers(lambda _: DromProvider(transport=httpx.MockTransport(reply)))
    filters = CarSearchFilters(
        brand="Toyota", model="Camry", year_from=2020, max_mileage_km=10000,
        transmission="cvt", fuel_type="hybrid", limit=1,
    )
    first = await factory("drom").search(filters)
    provider = factory("drom")
    again = await provider.search(filters.model_copy(update={"sort_by_price": True}))
    assert first[0].price == again[0].price and reads == 1
    updated = await provider.get_listing(again[0].external_id)
    assert reads == 2 and updated.price == 2100000
