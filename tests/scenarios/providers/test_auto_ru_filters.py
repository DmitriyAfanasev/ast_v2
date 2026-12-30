import asyncio
from urllib.parse import parse_qs

import httpx
import pytest
from app.domain.schemas import CarSearchFilters
from app.providers.auto_ru import AutoRuProvider
from support.auto_ru import URL
from support.auto_ru_pages import SEARCH_HTML


@pytest.mark.asyncio
async def test_search_sends_year_range_to_auto_ru():
    requests = []

    def handler(request):
        requests.append(str(request.url))
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=SEARCH_HTML + '<a href="/cars/bmw/x5/all/">X5</a>',
        )

    await AutoRuProvider(transport=httpx.MockTransport(handler)).search(
        CarSearchFilters(brand="BMW", model="X5", year_from=2020, year_to=2022)
    )
    assert (
        requests[-1]
        == "https://auto.ru/rossiya/cars/bmw/x5/all/?with_discount=false&year_from=2020&year_to=2022"
    )


@pytest.mark.asyncio
async def test_teramont_pro_search_uses_submodel_route() -> None:
    """Строит адрес отдельной подмодели Auto.ru без обращения к живой площадке."""
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Сохраняет путь и возвращает локальную фикстуру выдачи."""
        requests.append(str(request.url))
        return httpx.Response(200, headers={"content-type": "text/html"}, text=SEARCH_HTML)

    await AutoRuProvider(transport=httpx.MockTransport(handler)).search(
        CarSearchFilters(brand="Volkswagen", model="Teramont Pro", year_from=2026)
    )
    assert requests == [
        "https://auto.ru/rossiya/cars/volkswagen/teramont-pro/all/"
        "?with_discount=false&year_from=2026"
    ]


@pytest.mark.asyncio
async def test_search_uses_model_route_published_by_auto_ru() -> None:
    requests = []

    def handler(request):
        requests.append(str(request.url))
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=SEARCH_HTML + '<a href="/samara/cars/ford/f_250/used/">F-250</a>',
        )

    await AutoRuProvider(transport=httpx.MockTransport(handler)).search(
        CarSearchFilters(brand="Ford", model="F-250")
    )
    assert requests == [
        "https://auto.ru/rossiya/cars/ford/all/",
        "https://auto.ru/rossiya/cars/ford/f_250/all/?with_discount=false",
    ]


async def test_auto_ru_searches_mercedes_variants_at_separate_addresses() -> None:
    """Запрашивает оба маршрута E-Class, даже если первая выдача пуста."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Возвращает подтверждённую пустую выдачу Авто.ру."""
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text="<h1>Ничего не найдено</h1>",
        )

    provider = AutoRuProvider(transport=httpx.MockTransport(handler))
    found = await provider.search(
        CarSearchFilters(
            brand="Mercedes-Benz",
            model="E-Class",
            modification="E 300 или E 350",
            year_from=2026,
            search_recent_days=14,
            search_max_mileage_km=10_000,
            search_in_stock=True,
            search_no_damage=True,
        )
    )
    assert found == []
    assert [request.url.path for request in requests] == [
        "/rossiya/cars/mercedes/e_klasse-300/all/",
        "/rossiya/cars/mercedes/e_klasse-350/all/",
    ]
    for request in requests:
        assert dict(request.url.params) == {
            "with_discount": "false",
            "in_stock": "IN_STOCK",
            "resolution_filter": "is_accidents_ok",
            "top_days": "14",
            "year_from": "2026",
            "km_age_to": "10000",
        }


@pytest.mark.asyncio
async def test_search_uses_requested_cities_on_auto_ru() -> None:
    """Сохраняет город в маршруте модели и объединяет результаты городских запросов."""
    paths: list[str] = []

    both_started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        """Возвращает одну карточку, которую площадка показывает в двух городах."""
        paths.append(request.url.path)
        if len(paths) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), 2)
        html = SEARCH_HTML + (
            f'<div class="ListingItem"><a class="ListingItemTitle__link" href="{URL}">BMW</a>'
            '<div class="MetroListPlace__regionName">Самара</div></div>'
        )
        return httpx.Response(200, headers={"content-type": "text/html"}, text=html)

    provider = AutoRuProvider(transport=httpx.MockTransport(handler))
    result = await provider.search(
        CarSearchFilters(brand="BMW", model="X5", city="Москва или Самара"),
    )
    assert paths == [
        "/moskva/cars/bmw/x5/all/",
        "/samara/cars/bmw/x5/all/",
    ]
    assert [listing.city for listing in result] == ["Самара"]
    paths.clear()
    district = await provider.search(CarSearchFilters(brand="BMW", model="X5", city="ЦФО"))
    assert paths == ["/rossiya/cars/bmw/x5/all/"]
    assert not district


@pytest.mark.asyncio
async def test_new_search_uses_new_section():
    requests = []

    def handler(request):
        requests.append(str(request.url))
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=SEARCH_HTML,
        )

    await AutoRuProvider(transport=httpx.MockTransport(handler)).search(
        CarSearchFilters(brand="Ford", model="F-150", vehicle_condition="new", sort_by_price=True)
    )
    assert requests == [
        "https://auto.ru/rossiya/cars/ford/f_150/new/?with_discount=false&sort=price-asc",
    ]


@pytest.mark.asyncio
async def test_search_uses_model_path_for_simple_models() -> None:
    requests = []

    def handler(request):
        requests.append(str(request.url))
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=SEARCH_HTML,
        )

    await AutoRuProvider(transport=httpx.MockTransport(handler)).search(
        CarSearchFilters(brand="Ford", model="Ranger")
    )
    assert requests == [
        "https://auto.ru/rossiya/cars/ford/ranger/all/?with_discount=false",
    ]


@pytest.mark.asyncio
async def test_catalog_model_route_falls_back_on_404() -> None:
    """Запрашивает страницу марки, если локальный маршрут модели вернул 404."""
    requests = []

    def handler(request):
        requests.append(str(request.url))
        if "/ford/ranger/" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=SEARCH_HTML,
        )

    await AutoRuProvider(transport=httpx.MockTransport(handler)).search(
        CarSearchFilters(brand="Ford", model="Ranger")
    )
    assert requests == [
        "https://auto.ru/rossiya/cars/ford/ranger/all/?with_discount=false",
        "https://auto.ru/rossiya/cars/ford/all/?with_discount=false",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model_link,expected_path",
    [
        ('<a href="/cars/mazda/mx_30/all/">Mazda MX-30</a>', "/rossiya/cars/mazda/mx_30/all/"),
        ("", "/rossiya/cars/mazda/all/"),
    ],
)
async def test_search_uses_all_russia_even_when_model_route_is_resolved(
    monkeypatch,
    model_link,
    expected_path,
):
    provider = AutoRuProvider()
    requested = []

    async def fetch(url):
        requested.append(url)
        provider._search_html = model_link
        return []

    monkeypatch.setattr(provider, "fetch_listings", fetch)
    await provider.search(CarSearchFilters(brand="Mazda", model="MX-30", sort_by_price=True))
    assert all(url.startswith("https://auto.ru/rossiya/cars/") for url in requested)
    assert expected_path in requested[-1]
    assert "sort=price-asc" in requested[-1]


@pytest.mark.asyncio
async def test_auto_ru_search_uses_undiscounted_prices_and_recent_filter():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "text/html"}, text=SEARCH_HTML)

    await AutoRuProvider(transport=httpx.MockTransport(handler)).search(
        CarSearchFilters(search_recent_days=14, search_max_mileage_km=10_000, year_from=2026)
    )
    query = parse_qs(requests[-1].url.query.decode())
    assert query == {
        "with_discount": ["false"],
        "top_days": ["14"],
        "km_age_to": ["10000"],
        "year_from": ["2026"],
    }
    assert requests[-1].url.path == "/rossiya/cars/all/"


@pytest.mark.asyncio
@pytest.mark.parametrize("exclude_hybrids", [False, True])
async def test_search_sends_requested_engine_and_price_sort_to_auto_ru(
    exclude_hybrids: bool,
) -> None:
    """Проверяет порядок сегментов пути и числовые параметры запроса Auto.ru."""
    urls: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Записывает URL и возвращает HTML с известным маршрутом модели."""
        urls.append(request.url)
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=SEARCH_HTML + '<a href="/cars/bmw/x5/all/">X5</a>',
        )

    await AutoRuProvider(transport=httpx.MockTransport(handler)).search(
        CarSearchFilters(
            brand="BMW",
            model="X5",
            fuel_type="petrol",
            search_request="бензин, без гибридов" if exclude_hybrids else "бензин",
            transmission="automatic",
            engine_volume_cm3=2000,
            power_hp=155,
            search_max_mileage_km=10_000,
            sort_by_price=True,
        ),
    )
    path = "/rossiya/cars/bmw/x5/all/transmission-automatic/"
    assert urls[-1].path == path + ("engine-benzin/" if exclude_hybrids else "")
    assert urls[-1].params.get_list("engine_group") == (
        [] if exclude_hybrids else ["GASOLINE", "HYBRID"]
    )
    assert dict(urls[-1].params.remove("engine_group")) == {
        "with_discount": "false",
        "sort": "price-asc",
        "displacement_from": "2000",
        "power_from": "155",
        "km_age_to": "10000",
    }


async def test_automatic_search_retains_robot_listing(caplog: pytest.LogCaptureFixture) -> None:
    """Выдача автоматической группы не теряет найденное объявление с роботом."""
    html = SEARCH_HTML.replace("Автомат</div>", "Робот</div>")
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, text=html, headers={"content-type": "text/html"})
    )
    with caplog.at_level("INFO"):
        listings = await AutoRuProvider(transport=transport).search(
            CarSearchFilters(transmission="automatic"),
        )
    assert len(listings) == 1
    assert listings[0].transmission == "robot"
    assert "Auto.ru search parsed=1 matched=1 returned=1" in caplog.text
