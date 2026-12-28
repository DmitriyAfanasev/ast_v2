"""Sanitized genuine HTML slices fetched 2026-11-24 with plain httpx GET.
Source search: https://auto.ru/cars/bmw/x5/all/
Seller identity, prose and contacts omitted; vehicle values unchanged.
Fixtures embedded here to keep changes within the three authorized files.
"""

import asyncio
import json
from decimal import Decimal
from urllib.parse import parse_qs

import httpx
import pytest
from app.domain.schemas import CarSearchFilters
from app.domain.seller_type import SellerType, seller_type
from app.parsers.auto_ru import parse_auto_ru_html, validate_listing_url
from app.providers.auto_ru import AutoRuProvider
from app.providers.base import ProviderAccessRestricted, ProviderUnavailable


def test_detail_offer_jsonld_preserves_description_for_requested_url() -> None:
    """Связывает описание с запрошенной карточкой, даже если JSON-LD содержит Offer."""
    url = "https://auto.ru/cars/used/sale/porsche/cayenne/1160908875-599c34e3/"
    other_url = "https://auto.ru/cars/used/sale/bmw/x5/1160474816-cdb175de/"
    offers = [
        {
            "@type": "Product",
            "name": "BMW X5",
            "offers": {
                "@type": "Offer",
                "url": other_url,
                "price": 7000000,
                "priceCurrency": "RUB",
            },
        },
        {"@type": "Offer", "url": url, "price": 16500000, "priceCurrency": "RUB"},
    ]
    html = (
        '<script type="application/ld+json">' + json.dumps(offers) + "</script>"
        '<div class="CardDescriptionHTML-example">Стоимость указана с НДС.</div>'
    )
    listings = parse_auto_ru_html(html, page_url=url)
    assert next(item for item in listings if item.source_url == url).description_original == (
        "Стоимость указана с НДС."
    )
    assert (
        next(item for item in listings if item.source_url == other_url).description_original == ""
    )


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("AutoDealer", SellerType.BUSINESS), ("Person", SellerType.UNKNOWN)],
)
def test_seller_name_stays_with_its_own_offer(kind: str, expected: SellerType) -> None:
    """Сохраняет только название организации продавца в связанной карточке."""
    url = "https://auto.ru/cars/used/sale/porsche/cayenne/1160908875-599c34e3/"
    other_url = "https://auto.ru/cars/used/sale/bmw/x5/1160474816-cdb175de/"
    offers = [
        {
            "@type": "Offer",
            "url": url,
            "price": 16500000,
            "priceCurrency": "RUB",
            "seller": {
                "@type": kind,
                "name": "Тестовый автосалон",
                "email": "private@example.org",
            },
        },
        {"@type": "Offer", "url": other_url, "price": 7000000, "priceCurrency": "RUB"},
    ]
    html = '<script type="application/ld+json">' + json.dumps(offers) + "</script>"
    if kind == "Person":
        html += (
            '<div class="CardSellerNamePlace2__owner-info">'
            '<a class="CardSellerNamePlace2__name CardSellerNamePlace2__name_type_commercial">'
            'Тестовый автосалон</a></div>'
        )
    listings = {item.source_url: item for item in parse_auto_ru_html(html, page_url=url)}
    assert listings[url].extra["seller_organization"] == "Тестовый автосалон"
    assert seller_type(listings[url]) == expected
    assert seller_type(listings[other_url]) is None
    assert "private@example.org" not in listings[url].model_dump_json()
    assert "seller_organization" not in listings[other_url].extra


SEARCH_HTML = '<script type="application/ld+json">{"@type": "Product", "offers": {"@type": "AggregateOffer", "offers": [{"@context": "https://schema.org", "@type": "Offer", "image": {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/16019815/b3f4aeb1fbe7a2b4413718b4dcf66e90/320x240", "name": "BMW X5 M50d IV (G05/G18)"}, "url": "https://auto.ru/cars/used/sale/bmw/x5/1160474816-cdb175de/", "price": 7900000, "availability": "https://schema.org/InStock", "priceCurrency": "RUR", "priceValidUntil": "2026-12-01"}]}}</script><div class="ListingItemUniversalSpecs-GP8fF"><div class="ListingItemUniversalSpecs__header-vQNqM"><div class="ListingItemTitle"><a class="Link ListingItemTitle__link ListingItemUniversalSpecs__link-VWHbw" href="https://auto.ru/cars/used/sale/bmw/x5/1160474816-cdb175de/" target="_blank" rel="noopener">BMW X5 M50d IV (G05/G18), 2020, 141\xa0000\xa0км</a><div class="ListingItemTitle__inviewer"></div></div><div class="ListingItemUniversalSpecs__subtitle-TVmJO"><div class="ListingItemUniversalSpecs__complectationPrefix-LOcoq">Комплектация</div><div class="ListingItemUniversalSpecs__complectationValue-Xsrsu">M50d M Special by Individual</div><span>•</span>Белый</div></div><div class="ListingItemUniversalSpecs__specs-Wc68A"><div class="ListingItemUniversalSpecs__spec-S5lzA">3.0\xa0л,\xa0400\xa0л.с.,\xa0дизель</div><div class="ListingItemUniversalSpecs__spec-S5lzA">Внедорожник 5 дв.</div><div class="ListingItemUniversalSpecs__spec-S5lzA">Полный\xa0привод</div><div class="ListingItemUniversalSpecs__spec-S5lzA">Автомат</div></div></div>'  # noqa: E501 -- genuine HTML fixture
DETAIL_HTML = '<script type="application/ld+json">{"@context": "https://schema.org", "@type": "Product", "name": "BMW X5 M50d IV (G05/G18)", "brand": "BMW", "color": "белый", "productionDate": "2020", "offers": {"@context": "https://schema.org", "@type": "Offer", "url": "https://auto.ru/cars/used/sale/bmw/x5/1160474816-cdb175de/", "price": 7900000, "availability": "https://schema.org/InStock", "priceCurrency": "RUR", "name": "BMW X5 M50d IV (G05/G18)"}, "image": [{"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/16019815/b3f4aeb1fbe7a2b4413718b4dcf66e90/320x240", "width": "320", "height": "240", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/16019815/b3f4aeb1fbe7a2b4413718b4dcf66e90/456x342", "width": "456", "height": "342", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/16019815/b3f4aeb1fbe7a2b4413718b4dcf66e90/1200x900", "width": "1200", "height": "900", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/17698338/6fb2ac4383bb668af164c8b863b405b7/320x240", "width": "320", "height": "240", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/17698338/6fb2ac4383bb668af164c8b863b405b7/456x342", "width": "456", "height": "342", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/17698338/6fb2ac4383bb668af164c8b863b405b7/1200x900", "width": "1200", "height": "900", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/20315033/5a3b12220f8dfe07607bd7233d9dbb7d/320x240", "width": "320", "height": "240", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/20315033/5a3b12220f8dfe07607bd7233d9dbb7d/456x342", "width": "456", "height": "342", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/20315033/5a3b12220f8dfe07607bd7233d9dbb7d/1200x900", "width": "1200", "height": "900", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/16446884/3a001ef35814eeb972b7024613af4993/320x240", "width": "320", "height": "240", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/16446884/3a001ef35814eeb972b7024613af4993/456x342", "width": "456", "height": "342", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/16446884/3a001ef35814eeb972b7024613af4993/1200x900", "width": "1200", "height": "900", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/20785675/b6e079de188b3a1ffc2060290cd83965/320x240", "width": "320", "height": "240", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/20785675/b6e079de188b3a1ffc2060290cd83965/456x342", "width": "456", "height": "342", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/20785675/b6e079de188b3a1ffc2060290cd83965/1200x900", "width": "1200", "height": "900", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/20272960/728b64f67c7850c2231b2cb9ad9fa273/320x240", "width": "320", "height": "240", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/20272960/728b64f67c7850c2231b2cb9ad9fa273/456x342", "width": "456", "height": "342", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/20272960/728b64f67c7850c2231b2cb9ad9fa273/1200x900", "width": "1200", "height": "900", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/19700919/b37d53aee2aa0c06c11404b6314a50c0/320x240", "width": "320", "height": "240", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/19700919/b37d53aee2aa0c06c11404b6314a50c0/456x342", "width": "456", "height": "342", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/19700919/b37d53aee2aa0c06c11404b6314a50c0/1200x900", "width": "1200", "height": "900", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/19394128/0cb75d4bad49ecfdbe49bec3adb0b312/320x240", "width": "320", "height": "240", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/19394128/0cb75d4bad49ecfdbe49bec3adb0b312/456x342", "width": "456", "height": "342", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/19394128/0cb75d4bad49ecfdbe49bec3adb0b312/1200x900", "width": "1200", "height": "900", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/20410536/800f1243187dacffa69aafbe13e96d7e/320x240", "width": "320", "height": "240", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/20410536/800f1243187dacffa69aafbe13e96d7e/456x342", "width": "456", "height": "342", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/20410536/800f1243187dacffa69aafbe13e96d7e/1200x900", "width": "1200", "height": "900", "description": "Изображение BMW X5 M50d IV (G05/G18) BMW 2020"}], "aggregateRating": {"@context": "https://schema.org", "@type": "AggregateRating", "bestRating": 5, "reviewCount": 18, "worstRating": 1, "ratingValue": "4.7"}}</script><li class="CardInfoSummarySimpleRow-CY5TE"><div class="CardInfoSummarySimpleRow__label-uJbU8">Год выпуска</div><div class="CardInfoSummarySimpleRow__content-IIKcj"><a class="Link Link_color_black" href="https://auto.ru/cars/bmw/x5/2020-year/used/">2020</a></div></li><li class="CardInfoSummarySimpleRow-CY5TE"><div class="CardInfoSummarySimpleRow__label-uJbU8">Пробег</div><div class="CardInfoSummarySimpleRow__content-IIKcj">141\xa0000 км</div></li><li class="CardInfoSummaryComplexRow-CngDv"><div class="CardInfoSummaryComplexRow__cellLabel-i9fmL"><div class="CardInfoSummaryComplexRow__cellTitle-S_R1k">Двигатель</div><div class="CardInfoSummaryComplexRow__cellValue-Hka8p">3.0 л, 400\xa0л.с., <a class="Link Link_color_black" href="https://auto.ru/cars/bmw/x5/used/engine-dizel/">дизель</a></div></div></li><li class="CardInfoSummaryComplexRow-CngDv"><div class="CardInfoSummaryComplexRow__cellLabel-i9fmL"><div class="CardInfoSummaryComplexRow__cellTitle-S_R1k">Коробка</div><div class="CardInfoSummaryComplexRow__cellValue-Hka8p">автоматическая</div></div></li>'  # noqa: E501 -- genuine HTML fixture
URL = "https://auto.ru/cars/used/sale/bmw/x5/1160474816-cdb175de/"


def test_genuine_search_and_detail():
    for html in (SEARCH_HTML, DETAIL_HTML):
        (car,) = parse_auto_ru_html(html)
        assert (car.external_id, car.year, car.mileage_km) == ("1160474816-cdb175de", 2020, 141000)
        assert (car.fuel_type, car.transmission, car.power_hp) == (
            "diesel",
            "automatic",
            Decimal(400),
        )
        assert car.price == 7900000 and car.currency == "RUB"
        assert car.photos and car.engine_volume_cm3 is None
        assert car.freshness == "unknown" and not car.demonstration
        assert car.provenance["method"] == "public_html"
        assert "creator" not in str(car.originals) and "author" not in str(car.originals)


@pytest.mark.parametrize(
    "url",
    [
        "http://auto.ru/cars/used/sale/bmw/x5/1160474816-cdb175de/",
        URL.replace("auto.ru", "evil.auto.ru"),
        URL + "?redirect=http://127.0.0.1",
        URL.replace("/bmw/", "/../"),
        URL.replace("auto.ru", "auto.ru@127.0.0.1"),
    ],
)
def test_url_guard(url):
    with pytest.raises(ValueError):
        validate_listing_url(url)


def test_trackers_are_stripped():
    assert validate_listing_url(URL + "?utm_source=share&from=copy#x") == URL
    new_listing = "https://auto.ru/cars/new/group/lexus/gx/23625859/24007595/1133967224-c2e44cbb/"
    assert validate_listing_url(new_listing + "?itemFrom=card-group") == new_listing


def test_provider_single_fetch_filters_and_import() -> None:
    """Проверяет публичный маршрут поиска и импорт объявления по ID и URL."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Возвращает HTML списка или карточки без обращения к площадке."""
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=DETAIL_HTML if "/sale/" in request.url.path else SEARCH_HTML,
        )

    async def run() -> None:
        """Проверяет поиск и импорт через один экземпляр провайдера."""
        p = AutoRuProvider(transport=httpx.MockTransport(handler))
        cars = await p.search(
            CarSearchFilters(
                make="BMW",
                model="X5",
                year_min=2020,
                mileage_max=150000,
                fuel="diesel",
                transmission="automatic",
                price_max=8000000,
                currency="RUB",
            ),
        )
        assert len(cars) == 1 and len(requests) == 1
        search_url = requests[0].url
        assert search_url.host == "auto.ru"
        assert search_url.path == "/rossiya/cars/bmw/x5/all/transmission-automatic/engine-dizel/"
        assert dict(search_url.params) == {"with_discount": "false", "year_from": "2020"}
        assert (await p.get_listing(cars[0].external_id)).year == 2020
        assert (await p.get_listing_by_url(URL)).mileage_km == 141000
        assert await p.search(CarSearchFilters(year_min=2021)) == []
        assert await p.search(CarSearchFilters(budget_rub=1)) == []

    asyncio.run(run())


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


@pytest.mark.parametrize(
    "status,html",
    [
        (403, ""),
        (429, ""),
        (302, ""),
        (200, "<title>Captcha</title>"),
        (200, "<html>layout changed</html>"),
    ],
)
def test_unavailable_stops(status, html):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            status,
            headers={"content-type": "text/html", "location": "https://evil.example"},
            text=html,
        )

    async def run():
        with pytest.raises(ProviderUnavailable):
            await AutoRuProvider(transport=httpx.MockTransport(handler)).search(CarSearchFilters())
        assert len(requests) == 1

    asyncio.run(run())


def test_http_captcha_redirect_is_reported_as_access_restriction():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(302, headers={"location": "https://auto.ru/tmgrdfrend/showcaptcha"})

    async def run():
        with pytest.raises(ProviderAccessRestricted, match="CAPTCHA"):
            await AutoRuProvider(transport=httpx.MockTransport(handler)).search(CarSearchFilters())
        assert len(requests) == 1

    asyncio.run(run())


def test_visible_new_car_search_and_detail() -> None:
    """Разбирает цену, параметры и коммерческого продавца новой машины без JSON-LD."""
    url = "https://auto.ru/cars/new/group/bmw/x3/24054774/24063468/1130738207-ed3ce07f/"
    search = f'''<div class="ListingItemUniversal-abc">
      <a class="ListingItemTitle__link" href="{url}">BMW X3 Long 30L xDrive IV</a>
      <div class="ListingItemUniversalSpecs-abc">
        <div class="ListingItemUniversalSpecs__subtitle-x">Комплектация
          <div class="ListingItemUniversalSpecs__complectationValue-x">xDrive30L</div> • Чёрный
        </div><div>2.0 л, 258 л.с., бензин</div><div>Автомат</div>
      </div>
      <div class="ListingItemUniversalCondition-x">2025 Новый</div>
      <div class="ListingItemUniversalPrice-x"><div class="ListingItemUniversalPrice__title-x">
        от 8 740 000 ₽</div><div>8 990 000 ₽ без скидок</div></div></div>'''
    detail = """<h1 class="CardHead__title">BMW X3 Long 30L xDrive IV, 2025</h1>
      <div class="CardHead__infoItem CardHead__year">Новый</div>
      <a class="CardSellerNamePlace2__name CardSellerNamePlace2__name_type_commercial"
         href="/diler/test/">Тестовый автосалон</a>
      <div class="CardSellerNamePlace2__address"><span class="MetroListPlace__regionName">Самара</span></div>
      <div class="PriceUsedOfferNew-x">от 8 740 000 ₽ <div>8 990 000 ₽ без скидок</div></div>
      <li class="CardInfoSummaryComplexRow-x"><div class="CardInfoSummaryComplexRow__cellTitle-x">
      Двигатель</div><div class="CardInfoSummaryComplexRow__cellValue-x">2.0 л, 258 л.с., бензин</div></li>
      <li class="CardInfoSummaryComplexRow-x"><div class="CardInfoSummaryComplexRow__cellTitle-x">
      Коробка</div><div class="CardInfoSummaryComplexRow__cellValue-x">автоматическая</div></li>
      <li class="CardInfoSummaryComplexRow-x"><div class="CardInfoSummaryComplexRow__cellTitle-x">
      Цвет</div><div class="CardInfoSummaryComplexRow__cellValue-x">чёрный</div></li>
      <li class="CardInfoSummaryComplexRow-x"><div class="CardInfoSummaryComplexRow__cellTitle-x">
      Продажа с НДС</div><div class="CardInfoSummaryComplexRow__cellValue-x">Возможен вычет</div></li>
      <li class="ModificationInfo__option-x"><span class="ModificationInfo__optionName-x">
      Колёсная база</span><span class="ModificationInfo__optionValue-x">2975 мм</span></li>
      <div class="CardDescriptionHTML-x"><span>В комплектации:<br></span>
      <span>◽️ Диски R20;<br></span><span>◽️ Панорамная крыша;<br></span>
      <span>Другие услуги продавца<br></span><span>◽️ Кредит;</span></div>
      <div class="ImageGalleryDesktop__image-container"><img srcset="
      //photo.auto.ru/image/test/320x240 320w, //photo.auto.ru/image/test/1200x900 1200w"></div>"""
    assert validate_listing_url(url) == url
    for html, page_url in ((search, None), (detail, url)):
        (car,) = parse_auto_ru_html(html, page_url=page_url)
        assert car.source_url == url and car.price == 8990000 and car.year == 2025
        assert (car.fuel_type, car.transmission, car.color, car.power_hp) == (
            "petrol",
            "automatic",
            "black",
            Decimal(258),
        )
        assert car.extra["engine_volume_display"] == "2,0 л"
        if page_url:
            assert seller_type(car) == SellerType.BUSINESS
            assert car.extra["seller_organization"] == "Тестовый автосалон"
            assert car.photos == ["https://photo.auto.ru/image/test/1200x900"]
            assert car.extra["attributes"]["Продажа с НДС"] == "Возможен вычет"
            assert car.extra["catalog_specs"]["Колёсная база"] == "2975 мм"
            assert car.city == "Самара" and car.extra["vehicle_condition"] == "new"
            assert car.equipment == ["Диски R20", "Панорамная крыша"]


def test_visible_search_rejects_conditional_price_without_full_price():
    url = "https://auto.ru/cars/new/group/bmw/x3/24054774/24063468/1130738207-ed3ce07f/"
    html = f'''<div class="ListingItemUniversal-x"><a class="ListingItemTitle__link" href="{url}">
    BMW X3</a><div class="ListingItemUniversalPrice-x">от 8 740 000 ₽</div></div>'''
    with pytest.raises(ValueError):
        parse_auto_ru_html(html)


def test_new_detail_reads_price_without_confusing_order_status():
    url = "https://auto.ru/cars/new/group/ford/ranger/25156596/25156598/1160961848-6df7ad25/"
    html = """<h1 class="CardHead__title">Ford Ranger T6.2, 2026</h1>
      <div class="PriceUsedOfferNew-x"><div class="PriceUsedOfferNew__price-x">
      <div>На заказ</div><span class="OfferPriceCaption__price">8 500 000 ₽</span></div></div>"""
    (car,) = parse_auto_ru_html(html, page_url=url)
    assert car.price == 8500000 and car.source_url == url
    with pytest.raises(ValueError):
        parse_auto_ru_html(html.replace("8 500 000 ₽", "от 8 500 000 ₽"), page_url=url)


def test_benign_captcha_script_and_unknown_fields():
    (car,) = parse_auto_ru_html(
        SEARCH_HTML + '<script src="https://smartcaptcha.yandexcloud.net/captcha.js"></script>'
    )
    assert car.year == 2020
    bare = SEARCH_HTML[: SEARCH_HTML.index("</script>") + len("</script>")]
    (car,) = parse_auto_ru_html(bare)
    assert car.year is None and car.mileage_km is None and car.fuel_type is None


# Genuine sanitized detail DOM fetched with plain ASTAuto HTTP GET, 2026-11-24.
SCREENSHOT_HTML = '<script type="application/ld+json">{"@context": "https://schema.org", "@type": "Product", "name": "BMW X5 35i II (E70) Рестайлинг", "brand": "BMW", "color": "чёрный", "productionDate": "2010", "offers": {"@context": "https://schema.org", "@type": "Offer", "url": "https://auto.ru/cars/used/sale/bmw/x5/1131534283-6c63e01c/", "price": 1600000, "availability": "https://schema.org/InStock", "priceCurrency": "RUR", "name": "BMW X5 35i II (E70) Рестайлинг"}, "image": [{"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/2165736/b2356dc07b9f36be29f5db1af14f0ff4/320x240", "width": "320", "height": "240"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/2165736/b2356dc07b9f36be29f5db1af14f0ff4/456x342", "width": "456", "height": "342"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/2165736/b2356dc07b9f36be29f5db1af14f0ff4/1200x900", "width": "1200", "height": "900"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/6001602/f29b07f86894e6ed535ef498c48b9b30/320x240", "width": "320", "height": "240"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/6001602/f29b07f86894e6ed535ef498c48b9b30/456x342", "width": "456", "height": "342"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/6001602/f29b07f86894e6ed535ef498c48b9b30/1200x900", "width": "1200", "height": "900"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/15628906/5717f9016d96c6e0afbde656967bf847/320x240", "width": "320", "height": "240"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/15628906/5717f9016d96c6e0afbde656967bf847/456x342", "width": "456", "height": "342"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/15628906/5717f9016d96c6e0afbde656967bf847/1200x900", "width": "1200", "height": "900"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/2078735/f67db31222e31741d6b0ff8737a5950a/320x240", "width": "320", "height": "240"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/2078735/f67db31222e31741d6b0ff8737a5950a/456x342", "width": "456", "height": "342"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/2078735/f67db31222e31741d6b0ff8737a5950a/1200x900", "width": "1200", "height": "900"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/5555838/4009f43e49f5b91abc0d971198873401/320x240", "width": "320", "height": "240"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/5555838/4009f43e49f5b91abc0d971198873401/456x342", "width": "456", "height": "342"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/5555838/4009f43e49f5b91abc0d971198873401/1200x900", "width": "1200", "height": "900"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/20054636/2e3541005dfc776cded4aa3210f18b00/320x240", "width": "320", "height": "240"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/20054636/2e3541005dfc776cded4aa3210f18b00/456x342", "width": "456", "height": "342"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/20054636/2e3541005dfc776cded4aa3210f18b00/1200x900", "width": "1200", "height": "900"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/15416179/e3afee5451a7feca3a6bfae90f7f39aa/320x240", "width": "320", "height": "240"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/15416179/e3afee5451a7feca3a6bfae90f7f39aa/456x342", "width": "456", "height": "342"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/15416179/e3afee5451a7feca3a6bfae90f7f39aa/1200x900", "width": "1200", "height": "900"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/2032532/205b2e44041bc075b1d1e8baa16fed12/320x240", "width": "320", "height": "240"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/2032532/205b2e44041bc075b1d1e8baa16fed12/456x342", "width": "456", "height": "342"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/2032532/205b2e44041bc075b1d1e8baa16fed12/1200x900", "width": "1200", "height": "900"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/2092864/918e7fd33ca4c86ce47908b46e7da751/320x240", "width": "320", "height": "240"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/2092864/918e7fd33ca4c86ce47908b46e7da751/456x342", "width": "456", "height": "342"}, {"@context": "https://schema.org", "@type": "ImageObject", "contentUrl": "https://avatars.avto.ru/get-autoru-vos/2092864/918e7fd33ca4c86ce47908b46e7da751/1200x900", "width": "1200", "height": "900"}], "aggregateRating": {"@context": "https://schema.org", "@type": "AggregateRating", "bestRating": 5, "reviewCount": 60, "worstRating": 1, "ratingValue": "4.8"}}</script><h1 class="CardHead__title">BMW X5 35i II (E70) Рестайлинг, 2010</h1><li class="CardInfoSummarySimpleRow-CY5TE"><div class="CardInfoSummarySimpleRow__label-uJbU8">Год выпуска</div><div class="CardInfoSummarySimpleRow__content-IIKcj"><a class="Link Link_color_black" href="https://auto.ru/cars/bmw/x5/2010-year/used/">2010</a></div></li><li class="CardInfoSummarySimpleRow-CY5TE"><div class="CardInfoSummarySimpleRow__label-uJbU8">Пробег</div><div class="CardInfoSummarySimpleRow__content-IIKcj">146\xa0000 км</div></li><li class="CardInfoSummarySimpleRow-CY5TE"><div class="CardInfoSummarySimpleRow__label-uJbU8">Владельцы</div><div class="CardInfoSummarySimpleRow__content-IIKcj">1\xa0владелец</div></li><li class="CardInfoSummarySimpleRow-CY5TE"><div class="CardInfoSummarySimpleRow__label-uJbU8">Налог</div><div class="CardInfoSummarySimpleRow__content-IIKcj">45\xa0750\xa0₽ в год<div class="HoveredTooltip2-lNqGH CardInfoSummarySimpleRow__tooltipWrapper-jTvB6"><div class="Tooltip2 Tooltip2_animation_full CardInfoSummarySimpleRow__tooltip-VRji2 Tooltip2_theme_dark Tooltip2_hidden Tooltip2_withTail"></div></div></div></li><li class="CardInfoSummarySimpleRow-CY5TE"><div class="CardInfoSummarySimpleRow__label-uJbU8">Состояние</div><div class="CardInfoSummarySimpleRow__content-IIKcj">Не требует ремонта</div></li><li class="CardInfoSummarySimpleRow-CY5TE"><div class="CardInfoSummarySimpleRow__label-uJbU8">ПТС</div><div class="CardInfoSummarySimpleRow__content-IIKcj">Оригинал/Электронный</div></li><li class="CardInfoSummarySimpleRow-CY5TE"><div class="CardInfoSummarySimpleRow__label-uJbU8">Таможня</div><div class="CardInfoSummarySimpleRow__content-IIKcj">Растаможен</div></li><li class="CardInfoSummarySimpleRow-CY5TE"><div class="CardInfoSummarySimpleRow__label-uJbU8">Госномер</div><div class="CardInfoSummarySimpleRow__content-IIKcj">******|323</div></li><li class="CardInfoSummaryComplexRow-CngDv"><div class="CardInfoSummaryComplexRow__cellLabel-i9fmL"><div class="CardInfoSummaryComplexRow__cellTitle-S_R1k">Комплектация</div><span class="Link CardInfoSummaryComplexRow__cellValue-Hka8p CardInfoSummaryComplexRow__cellValue_complectationName-FquNT" role="button" tabindex="0">xDrive35i</span></div></li><li class="CardInfoSummaryComplexRow-CngDv"><div class="CardInfoSummaryComplexRow__cellLabel-i9fmL"><div class="CardInfoSummaryComplexRow__cellTitle-S_R1k">Двигатель</div><div class="CardInfoSummaryComplexRow__cellValue-Hka8p">3.0 л, 306\xa0л.с., <a class="Link Link_color_black" href="https://auto.ru/cars/bmw/x5/used/engine-benzin/">бензин</a></div></div></li><li class="CardInfoSummaryComplexRow-CngDv"><div class="CardInfoSummaryComplexRow__cellLabel-i9fmL"><div class="CardInfoSummaryComplexRow__cellTitle-S_R1k">Коробка</div><div class="CardInfoSummaryComplexRow__cellValue-Hka8p">автоматическая</div></div></li><li class="CardInfoSummaryComplexRow-CngDv"><div class="CardInfoSummaryComplexRow__cellLabel-i9fmL"><div class="CardInfoSummaryComplexRow__cellTitle-S_R1k">Привод</div><div class="CardInfoSummaryComplexRow__cellValue-Hka8p">полный</div></div></li><li class="CardInfoSummaryComplexRow-CngDv"><div class="CardInfoSummaryComplexRow__cellLabel-i9fmL"><div class="CardInfoSummaryComplexRow__cellTitle-S_R1k">Руль</div><div class="CardInfoSummaryComplexRow__cellValue-Hka8p">Левый</div></div></li><li class="CardInfoSummaryComplexRow-CngDv"><div class="CardInfoSummaryComplexRow__cellLabel-i9fmL"><div class="CardInfoSummaryComplexRow__cellTitle-S_R1k">Кузов</div><a class="Link Link_color_black CardInfoSummaryComplexRow__cellValue-Hka8p" href="https://auto.ru/cars/bmw/x5/used/body-allroad_5_doors/">внедорожник 5 дв.</a></div></li><li class="CardInfoSummaryComplexRow-CngDv"><div class="ColorIcon-zVfh9"></div><div class="CardInfoSummaryComplexRow__cellLabel-i9fmL"><div class="CardInfoSummaryComplexRow__cellTitle-S_R1k">Цвет</div><a class="Link Link_color_black CardInfoSummaryComplexRow__cellValue-Hka8p" href="https://auto.ru/cars/bmw/x5/used/color-chernyj/">чёрный</a></div></li><div class="CardDescriptionHTML-POcXq"><span>в идеальном состоянии  катализаторы не сняты кузов заводской краски</span></div>'  # noqa: E501


def test_screenshot_listing_visible_facts_and_photo_variants():
    (car,) = parse_auto_ru_html(SCREENSHOT_HTML)
    assert (car.year, car.mileage_km, car.price) == (2010, 146000, 1600000)
    assert (car.color, car.power_hp, car.fuel_type) == ("black", Decimal(306), "petrol")
    assert car.transmission == "automatic"
    assert car.engine_volume_cm3 is None
    assert car.extra["engine_volume_display"] == "3,0 л"
    assert car.extra["equipment_display"] == "xDrive35i"
    attributes = car.extra["attributes"]
    assert attributes == {
        "Год выпуска": "2010",
        "Пробег": "146 000 км",
        "Владельцы": "1 владелец",
        "Налог": "45 750 ₽ в год",
        "Состояние": "Не требует ремонта",
        "ПТС": "Оригинал/Электронный",
        "Таможня": "Растаможен",
        "Госномер": "******|323",
        "Комплектация": "xDrive35i",
        "Двигатель": "3.0 л, 306 л.с., бензин",
        "Коробка": "автоматическая",
        "Привод": "полный",
        "Руль": "Левый",
        "Кузов": "внедорожник 5 дв.",
        "Цвет": "чёрный",
        "Заголовок": "BMW X5 35i II (E70) Рестайлинг, 2010",
    }
    assert car.originals["public_vehicle_attributes"] == attributes
    assert car.provenance["verification"] == "seller_claims_unverified"
    assert car.description_original == (
        "в идеальном состоянии катализаторы не сняты кузов заводской краски"
    )
    assert len(car.photos) == 9
    assert all(url.endswith("/1200x900") for url in car.photos)
    assert car.equipment == []  # This public page exposes category counts, not options.


def test_search_display_enrichment():
    (car,) = parse_auto_ru_html(SEARCH_HTML)
    assert car.color == "white"
    assert car.extra["equipment_display"] == "M50d M Special by Individual"
    assert car.extra["engine_volume_display"] == "3,0 л"


def test_seller_equipment_columns_are_not_confused_with_services() -> None:
    """Извлекает пункты списка оснащения и исключает соседние рекламные услуги."""
    html = SCREENSHOT_HTML.replace(
        "<span>в идеальном состоянии  катализаторы не сняты кузов заводской краски</span>",
        "<span>Оснащение:<br/></span>"
        '<ul class="CardDescriptionHTML__columns-example">'
        '<li class="CardDescriptionHTML__columnsItem-example">Адаптивный круиз-контроль;</li>'
        '<li class="CardDescriptionHTML__columnsItem-example">Цифровая приборная панель.</li>'
        "</ul><span>После покупки доступны услуги:</span>"
        '<ul class="CardDescriptionHTML__columns-example">'
        '<li class="CardDescriptionHTML__columnsItem-example">Установка сигнализации</li>'
        "</ul>",
    )
    (car,) = parse_auto_ru_html(html)
    assert car.equipment == ["Адаптивный круиз-контроль", "Цифровая приборная панель"]
    assert "Оснащение:\nАдаптивный круиз-контроль;" in car.description_original
    assert "Установка сигнализации" not in car.equipment


def test_description_contacts_and_recommendation_isolation():
    recommendation = {
        "@type": "Offer",
        "url": URL,
        "price": 7900000,
        "priceCurrency": "RUR",
    }
    html = (
        SCREENSHOT_HTML.replace(
            "кузов заводской краски", "кузов заводской краски +7 (999) 123-45-67 test@example.org"
        )
        + '<div class="SellerContacts">Другой телефон 89998887766</div>'
    )
    html += '<script type="application/ld+json">' + json.dumps(recommendation) + "</script>"
    primary, other = parse_auto_ru_html(html)
    assert "999" not in primary.description_original
    assert "test@example.org" not in primary.description_original
    assert "[телефон скрыт]" in primary.description_original
    assert "[email скрыт]" in primary.description_original
    assert other.extra["attributes"] == {}
    assert other.description_original == "" and other.color is None
    assert other.engine_volume_cm3 is None and other.equipment == []


def test_public_equipment_list_keeps_options_not_category_counts():
    (car,) = parse_auto_ru_html(
        SCREENSHOT_HTML + '<section class="CardComplectation-DjPVr">'
        '<div class="CardComplectationGroups-h1bWO">Комфорт 11</div>'
        "<ul><li>Подогрев сидений</li><li>Круиз-контроль</li></ul></section>"
    )
    assert car.equipment == ["Подогрев сидений", "Круиз-контроль"]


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


def test_undiscounted_visible_price_overrides_jsonld():
    url = "https://auto.ru/cars/used/sale/bmw/x5/1160474816-cdb175de/"
    html = (
        DETAIL_HTML
        + """<div class="PriceUsedOfferNew-x">
        <span>от 2 400 000 ₽</span><span>2 800 000 ₽ без скидок</span></div>"""
    )
    car = next(car for car in parse_auto_ru_html(html, page_url=url) if car.source_url == url)
    assert car.price == 2_800_000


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
