import asyncio
import json
from base64 import b64encode
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from app.core.config import Settings
from app.domain.schemas import CarSearchFilters
from app.domain.seller_type import SellerType, seller_type
from app.parsers.drom import DromListingClosed, parse_drom_html, validate_listing_url
from app.providers.base import ProviderAccessRestricted, ProviderUnavailable, matches
from app.providers.drom import DromProvider, append_search_filters
from app.providers.registry import request_providers
from app.services.leasing_selection import score_listing

URL = "https://auto.drom.ru/novosibirsk/toyota/camry/116283061.html"
PHOTO = "https://s12.auto.drom.ru/photo/v2/example/gen600.jpg"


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


def vehicle(**changes):
    record = {
        "@type": "Car",
        "name": "Toyota Camry",
        "brand": {"@type": "Brand", "name": "Toyota"},
        "model": "Camry",
        "vehicleModelDate": "2025",
        "offers": {"@type": "Offer", "url": URL, "price": 4000000, "priceCurrency": "RUB"},
        "mileageFromOdometer": {"value": "8912", "unitCode": "KMT"},
        "image": {"@type": "ImageObject", "url": PHOTO},
        "vehicleIdentificationNumber": "528**************",
    }
    return record | changes


def ld(record):
    return '<script type="application/ld+json">' + json.dumps(record) + "</script>"


# Synthetic, sanitized fragments following public DOM inspected 2026-11-26.
SPECS = """<h1 data-ftid="page-title">Toyota Camry, 2025</h1>
<table data-ftid="bulletin-specifications">
<tr><th data-ftid="property">Двигатель</th>
<td data-ftid="value">бензин, 2.0 л, гибрид</td></tr>
<tr><th data-ftid="property">Мощность</th>
<td data-ftid="value">152 л.с., <button>налог</button></td></tr>
<tr><th data-ftid="property">Коробка передач</th><td data-ftid="value">вариатор</td></tr>
<tr><th data-ftid="property">Цвет</th><td data-ftid="value">черный</td></tr>
<tr><th data-ftid="property">Владельцы</th><td data-ftid="value">1</td></tr>
</table>
<div data-ftid="bulletin-description"><span data-ftid="value">Сервисная история.
+7 (999) 123-45-67 test@example.org</span></div>
<div data-ftid="bull-page_bull-gallery_thumbnails">
<a href="https://s12.auto.drom.ru/photo/v2/example/gen1200.jpg">Фото</a></div>"""
SEARCH_SPECS = f'''<a href="/toyota/camry/">Camry</a><div data-ftid="bulls-list_bull">
<a data-ftid="bull_title" href="{URL}">Toyota Camry, 2025</a>
<div data-ftid="bull_subtitle">2.0 AT Black Edition</div>
<div data-ftid="component_inline-bull-description">2.0 л (152 л.с.),
гибрид, вариатор, передний, 8 912 км</div></div>'''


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


@pytest.mark.parametrize(
    "banner",
    [
        '<div data-ftid="prevent_sold-title">Автомобиль снят с продажи</div>',
        '<div data-ftid="prevent_sold_archived-title">Автомобиль снят с продажи</div>',
        '<div data-ftid="bulletin-location-banner">Услуга покупки и привоза авто</div>',
    ],
)
async def test_search_in_stock_excludes_unavailable_detail(banner: str) -> None:
    """Исключает недоступную машину после загрузки страницы, даже если она есть в выдаче."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Возвращает одну карточку выдачи и её детальную страницу с отметкой площадки."""
        return httpx.Response(
            200,
            text=ld(vehicle()) + (banner if request.url.path.endswith(".html") else ""),
            headers={"content-type": "text/html"},
        )

    provider = DromProvider(transport=httpx.MockTransport(handler))
    assert await provider.search(CarSearchFilters(search_in_stock=True)) == []
    assert (await provider.get_listing_by_url(URL)).source_url == URL


def test_archived_drom_without_price_still_reports_withdrawal() -> None:
    """Распознаёт архив без цены и не делает вывода о состоявшейся продаже."""
    html = '<div data-ftid="prevent_sold_archived-title">Автомобиль снят с продажи</div>'
    with pytest.raises(DromListingClosed) as error:
        parse_drom_html(html, page_url=URL, require_active=True)
    assert not error.value.sold


def test_active_drom_ignores_unrelated_sale_notices() -> None:
    """Исключает скрытые отметки, рекомендации, описание и предложение привоза."""
    banner = '<div data-ftid="prevent_sold-title">Автомобиль продан</div>'
    html = (
        ld(vehicle())
        + f"<div hidden>{banner}</div>"
        + f'<div data-ftid="bulls-list_bull">{banner}</div>'
        + '<div data-ftid="bulletin-description">Автомобиль снят с продажи</div>'
        + '<div data-ftid="bulletin-location-banner">Услуга покупки и привоза авто</div>'
    )
    (car,) = parse_drom_html(html, page_url=URL, require_active=True)
    assert car.source_url == URL


@pytest.mark.parametrize(
    ("description", "trim", "accepted"),
    [
        ("— Модель: Toyota LC 300 Премиум", "", True),
        ("Модель: Toyota Land Cruiser 300<br>• Комплектация: «Премиум»", "", True),
        ("Премиальный внедорожник. Продаём премиум автомобили", "", False),
        ("Комплектация: Премиум за доплату", "", False),
        ("Модель: Toyota LC 300 Премиум<br>Комплектация: Комфорт", "", False),
        ("Модель: Toyota LC 300 Премиум", "Комфорт", False),
        ("Комплектация: Комфорт", "Премиум", True),
    ],
)
def test_drom_lc300_premium(description: str, trim: str, accepted: bool) -> None:
    """Проверяет 12-е поколение и комплектацию от разбора карточки до отбора предложения."""
    url = "https://auto.drom.ru/novosibirsk/toyota/land_cruiser/427417370.html"
    record = vehicle(name="Toyota Land Cruiser", model="Land Cruiser", vehicleModelDate="2026")
    record["offers"]["url"] = url
    markup = (
        ld(record)
        + f"""
        <table data-ftid="bulletin-specifications">
        <tr><th>Поколение</th><td><a>12 поколение</a></td></tr>
        <tr><th>Комплектация</th><td>{trim}</td></tr>
        </table><div data-ftid="bulletin-description"><span data-ftid="value">
        Продаём премиум авто<br>{description}</span></div>"""
    )
    (car,) = parse_drom_html(markup, page_url=url)
    filters = CarSearchFilters(brand="Toyota Land Cruiser 300", trim="премиум")
    assert matches(car, filters)
    assert (score_listing(car, filters) is not None) == accepted
    assert score_listing(car, filters.model_copy(update={"trim": None})) is not None
    for update in (
        {"source": "auto_ru"},
        {"model": "Land Cruiser Prado"},
        {"title": "Land Cruiser 200 Series"},
        {"extra": {"attributes": {"Поколение": "11 поколение"}}},
        {"extra": {}},
    ):
        other = car.model_copy(update=update)
        assert not matches(other, filters)
        assert score_listing(other, filters) is None


def test_private_seller_is_not_a_dealer_from_description() -> None:
    """Слова об официальном дилере в описании не меняют тип частного продавца."""
    record = vehicle(description="Автомобиль обслуживает официальный дилер")
    record["offers"]["seller"] = {"@type": "Person"}
    related = '<div data-ftid="bulls-list_bull"><div data-ftid="bulletin-card_dealer"></div></div>'
    (car,) = parse_drom_html(ld(record) + SPECS + related, page_url=URL)
    assert seller_type(car) == SellerType.INDIVIDUAL


@pytest.mark.parametrize(
    ("badge", "expected"),
    [(None, None), ("", SellerType.BUSINESS), ("Официальный дилер", SellerType.OFFICIAL_DEALER)],
)
def test_detail_reads_drom_seller_from_profile_link(
    badge: str | None,
    expected: SellerType | None,
) -> None:
    """Связывает публичное название продавца со ссылкой на его карточку."""
    seller = (
        '<a data-ftid="bulletin-card_title" href="/example-dealer/">Тестовый автосалон</a>'
        '<a href="/example-dealer/">Смотреть карточку продавца</a>'
    )
    if badge is not None:
        seller = (
            f'<div data-ftid="bulletin-card_dealer">{seller}'
            f'<span data-ftid="bulletin-seller-type">{badge}</span></div>'
        )
    (car,) = parse_drom_html(ld(vehicle()) + SPECS + seller, page_url=URL)
    assert car.extra["seller_organization"] == "Тестовый автосалон"
    assert seller_type(car) == expected


def test_detail_normalizes_visible_facts_without_inventing_displacement_or_vin():
    (car,) = parse_drom_html(ld(vehicle()) + SPECS, page_url=URL)
    assert (car.source, car.external_id, car.source_url) == ("drom", "116283061", URL)
    assert (car.brand, car.model, car.year, car.mileage_km) == ("Toyota", "Camry", 2025, 8912)
    assert (car.price, car.currency, car.country) == (4000000, "RUB", "RU")
    assert (car.fuel_type, car.transmission, car.color, car.power_hp) == (
        "hybrid",
        "cvt",
        "black",
        152,
    )
    assert car.engine_volume_cm3 is None and car.vin is None
    assert car.extra["engine_volume_display"] == "2,0 л"
    assert car.extra["attributes"]["Владельцы"] == "1"
    assert car.photos == [PHOTO.replace("gen600", "gen1200")]
    assert "test@example.org" not in car.description_original
    assert "999" not in car.description_original
    assert car.provenance["verification"] == "seller_claims_unverified"
    assert not car.demonstration


def test_drom_gallery_accepts_unnumbered_photo_host() -> None:
    """Сохраняет фото с s.auto.drom.ru и отбрасывает похожие посторонние домены."""
    cover = PHOTO.replace("s12.", "s.")
    full_size = cover.replace("gen600", "gen1200")
    markup = ld(vehicle(image={"@type": "ImageObject", "url": cover}))
    gallery = f"""
    <div data-ftid="bull-page_bull-gallery_thumbnails">
      <a href="{full_size}">Фото</a>
      <a href="https://s.auto.drom.ru.example.org/photo.jpg">Стороннее фото</a>
      <a href="https://s.drom.ru/photo.jpg">Другой домен</a>
      <a href="{PHOTO}">Второе фото</a>
      <a href="{full_size}">Дубликат</a>
    </div>"""
    (summary,) = parse_drom_html(markup)
    (detail,) = parse_drom_html(markup + gallery, page_url=URL)
    assert summary.photos == [cover]
    assert detail.photos == [full_size, PHOTO]


def test_search_card_keeps_the_listed_trim():
    (car,) = parse_drom_html(ld(vehicle()) + SEARCH_SPECS)
    assert car.extra["equipment_display"] == "2.0 AT Black Edition"


def test_seller_equipment_with_options_heading_and_dash_bullets():
    description = """Ключевые опции и оснащение:
— Панорамная стеклянная крыша с подсветкой Sky Lounge
— Автодоводчики дверей
— Камеры кругового обзора 360°, передние и задние парктроники
— Подогрев передних и задних сидений, обогрев руля и зеркал
— Внешний и внутренний спортивный пакет M Sport
О компании:
— Продажа автомобилей"""
    html = ld(vehicle()) + SPECS.replace(
        "Сервисная история.\n+7 (999) 123-45-67 test@example.org", description
    )
    (car,) = parse_drom_html(html, page_url=URL)
    assert len(car.equipment) == 5
    assert car.equipment[0].startswith("Панорамная")
    assert car.equipment[-1].endswith("M Sport")


def test_search_deduplicates_offers_and_cars_and_uses_card_facts():
    aggregate = {
        "@type": "Product",
        "offers": {
            "@type": "AggregateOffer",
            "offers": [vehicle()["offers"]],
        },
    }
    (car,) = parse_drom_html(ld(aggregate) + ld(vehicle()) + SEARCH_SPECS)
    assert (car.year, car.mileage_km, car.power_hp, car.transmission) == (2025, 8912, 152, "cvt")
    assert car.description_original == "" and car.color is None


def test_detail_facts_do_not_leak_into_recommendations():
    other = vehicle(offers=vehicle()["offers"] | {"url": URL.replace("116283061", "116283062")})
    primary, recommendation = parse_drom_html(ld(vehicle()) + ld(other) + SPECS, page_url=URL)
    assert primary.color == "black"
    assert recommendation.color is None and recommendation.description_original == ""


def test_power_without_displacement_does_not_become_liters():
    (car,) = parse_drom_html(
        ld(vehicle()) + SPECS.replace("бензин, 2.0 л, гибрид", "электро"), page_url=URL
    )
    assert car.power_hp == 152
    assert car.engine_volume_cm3 is None
    assert "engine_volume_display" not in car.extra


def test_missing_facts_stay_unknown_and_hidden_facts_are_ignored():
    (car,) = parse_drom_html(
        ld(vehicle(vehicleModelDate=None, mileageFromOdometer=None))
        + "<div hidden>"
        + SPECS
        + "</div>",
        page_url=URL,
    )
    assert car.year is None and car.mileage_km is None
    assert car.color is None and car.power_hp is None
    assert car.description_original == ""


def test_empty_search_is_distinguished_from_unknown_or_broken_markup():
    assert parse_drom_html(ld({"@type": "AggregateOffer", "offers": []})) == []
    for html in (
        "<html>layout changed</html>",
        ld(vehicle(offers={})),
        ld(
            {
                "@type": "AggregateOffer",
                "offers": [{"@type": "Offer", "price": 1}],
            }
        ),
    ):
        with pytest.raises(ValueError):
            parse_drom_html(html)


@pytest.mark.parametrize(
    "url",
    [
        URL.replace("https:", "http:"),
        URL.replace("auto.drom.ru", "auto.drom.ru.evil.example"),
        URL.replace("auto.drom.ru", "127.0.0.1"),
        URL.replace("auto.drom.ru", "user@auto.drom.ru"),
        URL.replace("auto.drom.ru", "auto.drom.ru:8443"),
        URL.replace("/toyota/", "/../"),
        URL + "?redirect=https://evil.example",
        URL.replace("/116283061.html", "/"),
        "https://baza.drom.ru/toyota/camry/116283061.html",
    ],
)
def test_unsafe_urls_are_rejected(url):
    with pytest.raises(ValueError):
        validate_listing_url(url)


def test_legacy_city_url_and_tracking_parameters():
    legacy = "https://novosibirsk.drom.ru/toyota/camry/116283061.html"
    assert validate_listing_url(legacy + "?utm_source=share#photos") == URL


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


def test_description_equipment_is_extracted_without_advertising_or_contacts():
    details = """<div data-ftid="bulletin-description"><span data-ftid="value">
    Акция!<br/>• Скидка 10%<br/>Комплектация «Актив»:<br/>
    • Камера заднего вида<br/>• Климат-контроль 2-зонный<br/>
    • Телефон +7 (999) 123-45-67<br/>Контакты дилера:<br/>• Реклама
    </span></div>"""
    (car,) = parse_drom_html(ld(vehicle()) + details, page_url=URL)
    assert car.equipment == ["Камера заднего вида", "Климат-контроль 2-зонный"]
    assert "999" not in car.description_original


def test_new_car_condition_is_preserved_from_listing():
    details = """<table data-ftid="bulletin-specifications"><tr>
    <th data-ftid="property">Пробег</th><td data-ftid="value">новый автомобиль</td>
    </tr></table>"""
    (car,) = parse_drom_html(ld(vehicle()) + details, page_url=URL)
    assert car.extra["vehicle_condition"] == "new"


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
