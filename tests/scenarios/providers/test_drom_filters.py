import asyncio
from base64 import b64encode
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from app.core.config import Settings
from app.domain.schemas import CarSearchFilters
from app.offers.selection.ranking import score_listing
from app.providers.base import ProviderUnavailable
from app.providers.drom import DromProvider, append_search_filters
from support.drom import SEARCH_SPECS, SPECS, URL, ld, vehicle


@pytest.mark.parametrize("detail", [False, True])
async def test_drom_uses_shared_proxy(
    monkeypatch: pytest.MonkeyPatch,
    detail: bool,
) -> None:
    """Проверяет CONNECT к тестовому прокси и отсутствие прямого повтора при отказе."""
    requests: list[bytes] = []

    async def reject(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Принимает только заголовки туннеля без соединения с площадкой."""
        try:
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(reject, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        prefix = "http://" if detail else ""
        settings = Settings(
            _env_file=None,
            marketplace_transport="http",
            auto_ru_proxy_server=f"{prefix}127.0.0.1:{port}",
            auto_ru_proxy_username="user",
            auto_ru_proxy_password="p@ss:/#",
        )
        monkeypatch.setattr("app.providers.drom.get_settings", lambda: settings)
        provider = DromProvider()
        with pytest.raises(ProviderUnavailable, match="через прокси"):
            if detail:
                await provider.get_listing_by_url(URL)
            else:
                await provider.search(CarSearchFilters(brand="Toyota", model="Camry"))
    assert len(requests) == 1
    assert requests[0].startswith(b"CONNECT auto.drom.ru:443 HTTP/1.1")
    assert b"Proxy-Authorization: Basic " + b64encode(b"user:p@ss:/#") in requests[0]


async def test_drom_explicit_transport_takes_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    """Не заменяет проверяющий IP транспорт прокси и не выводит ошибочный адрес."""
    settings = Settings(
        _env_file=None,
        marketplace_transport="http",
        auto_ru_proxy_server="http://user:secret@localhost:bad",
    )
    monkeypatch.setattr("app.providers.drom.get_settings", lambda: settings)
    with pytest.raises(ProviderUnavailable, match="адрес HTTP-прокси") as error:
        await DromProvider().get_listing_by_url(URL)
    assert "secret" not in str(error.value)

    def handle(request: httpx.Request) -> httpx.Response:
        """Возвращает карточку только при прямом вызове переданного транспорта."""
        assert "Proxy-Authorization" not in request.headers
        return httpx.Response(
            200, text=ld(vehicle()) + SPECS, headers={"content-type": "text/html"}
        )

    provider = DromProvider(transport=httpx.MockTransport(handle))
    assert (await provider.get_listing_by_url(URL)).source_url == URL


async def test_petrol_e300_reaches_detail_and_keeps_hybrid_fuel() -> None:
    """Догружает гибрид из краткой выдачи и подтверждает бензин по двигателю Дрома."""
    url = "https://auto.drom.ru/moscow/mercedes-benz/e-class/849430688.html"
    record = vehicle(
        brand="Mercedes-Benz",
        model="E-Class",
        name="Mercedes-Benz E-Class",
        vehicleModelDate="2026",
        datePublished=datetime.now(UTC).isoformat(),
        offers={**vehicle()["offers"], "url": url},
    )
    summary = SEARCH_SPECS.replace(URL, url).replace("2.0 AT Black Edition", "E 300 AT")
    detail = SPECS.replace("Toyota Camry, 2025", "Mercedes-Benz E-Class, 2026").replace(
        "</table>",
        '<tr><th data-ftid="property">Комплектация</th>'
        '<td data-ftid="value">E 300 AT 4MATIC AMG Line Advanced</td></tr></table>',
    )

    def handler(request: httpx.Request) -> httpx.Response:
        """В сводке виден только гибрид, в таблице также указан бензин."""
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=ld(record) + (detail if str(request.url) == url else summary),
        )

    provider = DromProvider(transport=httpx.MockTransport(handler))
    filters = CarSearchFilters(
        brand="Mercedes-Benz",
        model="E-Class",
        modification="E 300 или E 350",
        fuel_type="petrol",
        year_from=2026,
        search_recent_days=14,
        search_colors=["black"],
    )
    (car,) = await provider.search(filters)
    assert car.source_url == url and car.fuel_type == "hybrid"
    assert score_listing(car, filters) is not None
    strict = filters.model_copy(update={"search_request": "Бензин, гибриды не предлагать"})
    assert await provider.search(strict) == []
    assert score_listing(car, strict) is None


async def test_single_drom_color_uses_canonical_search_path() -> None:
    """Запрашивает страницу с цветом в пути, сохраняя фильтры письма Mercedes."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Имитирует редирект при старом URL и штатную пустую выдачу на каноническом."""
        requests.append(request)
        if "colorid[]" in request.url.params:
            return httpx.Response(
                301,
                headers={
                    "Location": "/mercedes-benz/e-class/benzin/color-black/",
                },
            )
        return httpx.Response(
            200,
            text="<h1>По заданным условиям не найдено ни одного объявления</h1>",
            headers={"content-type": "text/html"},
        )

    provider = DromProvider(transport=httpx.MockTransport(handler))
    filters = CarSearchFilters(
        brand="Mercedes-Benz",
        model="E-Class",
        modification="E 300 или E 350",
        fuel_type="petrol",
        search_colors=["black"],
        search_in_stock=True,
        search_no_damage=True,
        search_max_mileage_km=10_000,
        year_from=2026,
    )
    assert await provider.search(filters) == []
    assert len(requests) == 2
    for request in requests:
        assert request.url.path == "/mercedes-benz/e-class/benzin/color-black/"
        assert dict(request.url.params) == {
            "whereabouts[]": "0",
            "unsold": "1",
            "damaged": "2",
            "minyear": "2026",
            "maxprobeg": "10000",
        }


async def test_provider_filters_one_page_and_imports_known_id():
    calls = []

    def reply(request):
        calls.append(request)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html"},
            text=ld(vehicle()) + (SPECS if request.url.path.endswith(".html") else SEARCH_SPECS),
        )

    p = DromProvider(transport=httpx.MockTransport(reply))
    cars = await p.search(
        CarSearchFilters(
            brand="Toyota",
            model="Camry",
            year_from=2020,
            max_mileage_km=10000,
            transmission="cvt",
            fuel_type="hybrid",
            limit=1,
        )
    )
    assert len(cars) == 1 and len(calls) == 2
    assert (
        str(calls[0].url)
        == "https://auto.drom.ru/toyota/camry/hybrid/?transmission%5B%5D=3&minyear=2020"
    )
    assert (await p.get_listing(cars[0].external_id)).color == "black"
    assert await p.search(CarSearchFilters(year_from=2026)) == []
    assert await p.search(CarSearchFilters(budget_rub=1)) == []
    before = len(calls)
    assert await p.search(CarSearchFilters(countries=["DE"])) == []
    with pytest.raises(ValueError):
        await p.search(CarSearchFilters(price_max=100))
    with pytest.raises(ValueError):
        await p.get_listing_by_url(URL + "?url=https://evil.example")
    assert len(calls) == before
    with pytest.raises(ProviderUnavailable):
        await DromProvider(transport=httpx.MockTransport(reply)).get_listing("116283061")


async def test_provider_searches_the_requested_year_page():
    calls = []

    def reply(request):
        calls.append(str(request.url))
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html"},
            text=ld(vehicle()) + (SPECS if request.url.path.endswith(".html") else SEARCH_SPECS),
        )

    provider = DromProvider(transport=httpx.MockTransport(reply))
    await provider.search(
        CarSearchFilters(brand="Toyota", model="Camry", year_from=2020, year_to=2020)
    )
    assert calls[0] == "https://auto.drom.ru/toyota/camry/year-2020/"


@pytest.mark.asyncio
async def test_provider_keeps_city_on_model_and_year_routes() -> None:
    """Запрашивает городскую страницу модели и отсеивает соседние города."""
    paths: list[str] = []
    summary = (
        SEARCH_SPECS.replace('href="/toyota/camry/"', 'href="/novosibirsk/toyota/camry/"')
        .replace(
            'data-ftid="bull_subtitle"',
            'data-ftid="bull_location"',
        )
        .replace("2.0 AT Black Edition", "Новосибирск")
    )
    other_url = URL.replace("novosibirsk", "berdsk").replace("116283061", "116283062")
    other = vehicle(offers={"url": other_url, "price": 3000000, "priceCurrency": "RUB"})

    def reply(request: httpx.Request) -> httpx.Response:
        """Отдаёт карточки города и ближайшего населённого пункта."""
        paths.append(request.url.path)
        body = (
            SPECS + '<div data-ftid="city"><span data-ftid="value">Новосибирск</span></div>'
            if request.url.path.endswith(".html")
            else summary
            + ld(other)
            + summary.replace(URL, other_url).replace("Новосибирск", "Бердск")
        )
        return httpx.Response(200, headers={"content-type": "text/html"}, text=ld(vehicle()) + body)

    provider = DromProvider(transport=httpx.MockTransport(reply))
    result = await provider.search(
        CarSearchFilters(brand="Toyota", model="Camry", city="Новосибирск", year_from=2025),
    )
    assert paths == [
        "/novosibirsk/toyota/camry/",
        urlsplit(URL).path,
    ]
    assert [listing.city for listing in result] == ["Новосибирск"]


async def test_year_search_follows_only_advertised_pagination():
    calls = []

    def reply(request):
        calls.append(str(request.url))
        next_link = (
            '<a href="/toyota/camry/year-2020/page2/">2</a>'
            if request.url.path == "/toyota/camry/year-2020/"
            else ""
        )
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html"},
            text=ld(vehicle())
            + next_link
            + (SPECS if request.url.path.endswith(".html") else SEARCH_SPECS),
        )

    provider = DromProvider(transport=httpx.MockTransport(reply))
    await provider.search(
        CarSearchFilters(brand="Toyota", model="Camry", year_from=2020, year_to=2020, limit=100)
    )
    assert calls[:2] == [
        "https://auto.drom.ru/toyota/camry/year-2020/",
        "https://auto.drom.ru/toyota/camry/year-2020/page2/",
    ]
    assert not any("page3" in url for url in calls)


async def test_ford_f150_uses_drom_model_path_and_matches_display_name():
    calls = []
    url = "https://auto.drom.ru/moscow/ford/f150/116283061.html"
    record = vehicle(
        name="Ford F150",
        brand={"@type": "Brand", "name": "Ford"},
        model="F150",
        offers={"@type": "Offer", "url": url, "price": 4000000, "priceCurrency": "RUB"},
    )

    def reply(request):
        calls.append(str(request.url))
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html"},
            text=ld(record),
        )

    cars = await DromProvider(transport=httpx.MockTransport(reply)).search(
        CarSearchFilters(brand="Ford", model="F-150")
    )
    assert calls == ["https://auto.drom.ru/ford/f150/", url]
    assert len(cars) == 1
    assert cars[0].model == "F150"


async def test_lexus_catalog_route_keeps_variant_on_brand_fallback() -> None:
    """Запрашивает точную модификацию и сохраняет её при переходе на страницу марки."""
    paths: list[str] = []
    exact = "https://auto.drom.ru/lexus/rx350h/116283061.html"
    other = "https://auto.drom.ru/lexus/rx350/116283062.html"
    hybrid = vehicle(
        name="Lexus RX350h",
        brand="Lexus",
        model="RX350h",
        offers={"@type": "Offer", "url": exact, "price": 4000000, "priceCurrency": "RUB"},
    )
    petrol = vehicle(
        name="Lexus RX350",
        brand="Lexus",
        model="RX350",
        offers={"@type": "Offer", "url": other, "price": 3800000, "priceCurrency": "RUB"},
    )

    def reply(request: httpx.Request) -> httpx.Response:
        """Возвращает ошибку URL модели и две модификации на странице марки."""
        paths.append(request.url.path)
        if request.url.path == "/lexus/rx350h/":
            return httpx.Response(404)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html"},
            text=ld(hybrid) + (ld(petrol) if request.url.path == "/lexus/" else ""),
        )

    cars = await DromProvider(transport=httpx.MockTransport(reply)).search(
        CarSearchFilters(brand="Лексус", model="RX", modification="350h")
    )
    assert paths == ["/lexus/rx350h/", "/lexus/", "/lexus/rx350h/116283061.html"]
    assert [car.source_url for car in cars] == [exact]


async def test_new_car_search_requests_price_sorting():
    calls = []

    def reply(request):
        calls.append(str(request.url))
        return httpx.Response(
            200, headers={"Content-Type": "text/html"}, text=ld(vehicle()) + SEARCH_SPECS
        )

    await DromProvider(transport=httpx.MockTransport(reply)).search(
        CarSearchFilters(brand="Toyota", model="Camry", vehicle_condition="new", sort_by_price=True)
    )
    assert calls[0] == "https://auto.drom.ru/toyota/camry/new/?order=price"


async def test_new_car_and_exact_year_use_query_parameters():
    calls = []

    def reply(request):
        calls.append(str(request.url))
        return httpx.Response(
            200, headers={"Content-Type": "text/html"}, text=ld(vehicle()) + SEARCH_SPECS
        )

    await DromProvider(transport=httpx.MockTransport(reply)).search(
        CarSearchFilters(
            brand="Toyota",
            model="Camry",
            vehicle_condition="new",
            year_from=2025,
            year_to=2025,
            sort_by_price=True,
        )
    )
    assert (
        calls[0] == "https://auto.drom.ru/toyota/camry/new/?minyear=2025&maxyear=2025&order=price"
    )


@pytest.mark.asyncio
async def test_search_sends_requested_engine_and_price_sort_to_drom():
    calls = []

    def reply(request):
        calls.append(str(request.url))
        return httpx.Response(
            200, headers={"Content-Type": "text/html"}, text=ld(vehicle()) + SEARCH_SPECS
        )

    provider = DromProvider(transport=httpx.MockTransport(reply))
    await provider.search(
        CarSearchFilters(
            brand="Toyota",
            model="Camry",
            fuel_type="petrol",
            transmission="automatic",
            engine_volume_cm3=2000,
            power_hp=155,
            drive="front",
            search_max_mileage_km=10000,
            sort_by_price=True,
        )
    )
    search_url = next(url for url in calls if "/benzin/" in url)
    query = parse_qs(urlsplit(search_url).query)
    assert query["transmission[]"] == ["2", "3", "4", "5"]
    assert query["minpower"] == ["155"] and "maxpower" not in query
    assert query["mv"] == ["2.0"] and "xv" not in query
    assert query["privod"] == ["1"] and query["maxprobeg"] == ["10000"]
    assert query["order"] == ["price"]


def test_robot_filter_uses_only_robot_code() -> None:
    """Явный запрос робота передаёт Дрому только код роботизированной коробки."""
    url, _ = append_search_filters(
        CarSearchFilters(transmission="robot"),
        "https://auto.drom.ru/porsche/panamera/",
        "https://auto.drom.ru/porsche/",
    )
    assert parse_qs(urlsplit(url).query)["transmission[]"] == ["4"]
