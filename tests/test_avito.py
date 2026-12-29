"""Проверяет обработку прямых ссылок и карточек Авито без доступа к сети."""

import asyncio
import logging
import os
import threading
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import cv2
import numpy as np
import pytest
from app.cli.avito_verify import wait_for_listing
from app.core.config import Settings
from app.documents.photos import proposal_photo
from app.domain.errors import InvalidListing, ListingExcluded
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_type import SellerType, seller_type
from app.parsers.avito import build_search_url, parse_avito_listing, validate_listing_url
from app.providers.avito import (
    AvitoAccessRestricted,
    AvitoBrowser,
    AvitoProvider,
    collect_gallery_photos,
    route_listing_request,
)
from app.providers.avito_check.solver import AvitoCheck, CheckOutcome
from app.providers.base import (
    ProviderRequestRejected,
    ProviderUnavailable,
    matches,
)
from app.providers.browser_profile import lock_browser_profile
from app.providers.codex_search import CodexSearchProvider
from app.quotes.links import resolve_link
from app.services.offer_location import confirm_offer_location
from patchright.sync_api import Page, Route
from PIL import Image
from pydantic import SecretStr, ValidationError
from scrapling import Selector
from scrapling.engines.toolbelt.custom import Response

URL = "https://www.avito.ru/moskva/avtomobili/aston_martin_dbx_4.0_at_2026_8219686430"
PHOTO = "https://10.img.avito.st/image/1/car"
CARD = f"""
<html><head>
<link rel="canonical" href="{URL}">
<meta property="product:price:amount" content="43046600">
<meta property="product:price:currency" content="RUB">
</head><body>
<h1 data-marker="item-view/title-info">Aston Martin DBX 4.0 AT, 2026&nbsp;</h1>
<span data-marker="item-view/item-price">43&nbsp;046&nbsp;600 ₽</span>
<div data-marker="item-view/main-gallery">
  <img src="{PHOTO}" alt="Новый Aston Martin DBX 4.0 AT, 2026, цена 43046600 руб., Москва">
  <img src="{PHOTO}"><img src="https://img.avito.st.example.org/x">
  <img src="http://10.img.avito.st/image/unsafe">
</div>
<div data-marker="item-view/item-params"><ul>
  <li><span>Год выпуска:</span> 2026</li><li>Модификация: 4.0 AT (707 л.с.)</li>
  <li>Объём двигателя: 4 л</li><li>Тип двигателя: Бензин</li>
  <li>Коробка передач: Автомат</li><li>Привод: Полный</li>
  <li>Цвет: Зелёный</li><li>Тип кузова: Внедорожник 5-дверный</li>
  <li>VIN или номер кузова: скрыто</li>
</ul></div>
<div data-marker="item-view/item-description">
  <p>Цена с НДС.</p><p>Комплектация:</p><p>• Обогрев руля</p><p>seller@example.org</p>
</div>
<div data-marker="item"><img src="https://10.img.avito.st/image/other"></div>
</body></html>
"""


def test_search_encodes_brand_and_model() -> None:
    """Передаёт марку и модель через текстовый запрос, сохраняя спецсимволы."""
    url = build_search_url(CarSearchFilters(brand="BMW", model="X5"))
    assert urlsplit(url).path == "/rossiya/avtomobili"
    assert parse_qs(urlsplit(url).query) == {"q": ["BMW X5"]}


def test_listing_url_drops_tracking_and_validates_host() -> None:
    """Сохраняет только ссылку на автомобиль Avito без параметров слежения."""
    assert validate_listing_url("/moskva/avtomobili/bmw_x5_123456789?context=x") == (
        "https://www.avito.ru/moskva/avtomobili/bmw_x5_123456789"
    )
    with pytest.raises(InvalidListing):
        validate_listing_url("https://example.com/moskva/avtomobili/bmw_x5_123456789")


@pytest.mark.parametrize("host", ["www.avito.ru", "m.avito.ru", "avito.ru"])
def test_direct_car_link(host: str) -> None:
    """Сохраняет точку в объёме двигателя и удаляет контекст до постановки в очередь."""
    url = URL.replace("www.avito.ru", host) + "/?context=x&utm_source=y#gallery"
    assert resolve_link(url) == ("avito", URL)
    assert CodexSearchProvider._canonical_links([url]) == []


@pytest.mark.parametrize(
    "url",
    [
        URL.replace("https:", "http:"),
        URL.replace("www.avito.ru", "avito.ru.example.org"),
        URL.replace("www.avito.ru", "user@www.avito.ru"),
        URL.replace("avtomobili", "zapchasti"),
        URL.replace("4.0", "4/../0"),
        "https://www.avito.ru/rossiya/avtomobili?q=dbx",
    ],
)
def test_rejects_non_car_links(url: str) -> None:
    """Отсекает выдачу, другие категории и недопустимые адреса."""
    with pytest.raises(InvalidListing):
        resolve_link(url)


@pytest.mark.parametrize(
    ("kind", "label", "expected"),
    [
        ("AutoDealer", "Официальный дилер", SellerType.OFFICIAL_DEALER),
        ("AutoDealer", "Компания", SellerType.OFFICIAL_DEALER),
        ("Person", "Компания", SellerType.UNKNOWN),
    ],
)
def test_dealer_badge_requires_consistent_seller(
    kind: str,
    label: str,
    expected: SellerType,
) -> None:
    """Признаёт официального дилера по метке, если тип продавца ей не противоречит."""
    markup = (
        '<script type="application/ld+json">'
        '{"@type":"Car","offers":{"seller":{"@type":"' + kind + '"}}}</script>'
        f'<span data-marker="seller-info/type">{label}</span>'
    )
    if label == "Компания":
        markup += '<span data-marker="seller-info/badge">Официальный дилер</span>'
    car = parse_avito_listing(Selector(CARD.replace("</body>", markup + "</body>")), page_url=URL)
    assert seller_type(car) == expected


def test_visible_vehicle_facts() -> None:
    """Разбирает составную марку, цену, параметры и только галерею выбранной машины."""
    car = parse_avito_listing(Selector(CARD), page_url=URL)
    assert (car.brand, car.model, car.year) == ("Aston Martin", "DBX", 2026)
    assert (car.external_id, car.source_url, car.source) == ("8219686430", URL, "avito")
    assert (car.price, car.currency) == (Decimal("43046600"), "RUB")
    assert (car.power_hp, car.transmission, car.fuel_type) == (707, "automatic", "petrol")
    assert car.color == "green"
    assert car.extra["engine_volume_display"] == "4 л"
    attrs = car.extra["attributes"]
    assert isinstance(attrs, dict) and attrs["Кузов"] == "Внедорожник 5-дверный"
    assert "VIN или номер кузова" not in attrs
    assert car.photos == [PHOTO]
    assert car.city == "Москва" and car.extra["vehicle_condition"] == "new"
    assert car.equipment == ["Обогрев руля"]
    assert "seller@example.org" not in car.description_original


@pytest.mark.parametrize(
    ("address", "city"),
    [
        ("Московская область, г. Химки, ул. Кирова, 10", "Химки"),
        (
            "Ленинградская обл., Всеволожский р-н, Заневское городское поселение, "
            "Кудрово, пр-т Строителей, 25",
            "Кудрово",
        ),
    ],
)
def test_address_takes_precedence_over_subway_and_gallery_caption(address: str, city: str) -> None:
    """Город берётся из адреса, даже если заголовок дополнен значком состояния."""
    html = CARD.replace("</h1>", "<span>Новый</span></h1>").replace(
        "</body>",
        f"""
        <meta itemprop="addressLocality" content="Москва">
        <div id="item-view-address"><div><h2>Расположение</h2>
          <div><div><span>{address}</span>
          <div><span>Ховрино</span> 10 мин.</div></div></div>
        </div></div></body>
        """,
    )
    car = parse_avito_listing(Selector(html), page_url=URL)
    assert car.city == city
    assert car.extra["vehicle_condition"] == "new"


@pytest.mark.parametrize(
    ("region", "accepted"),
    [("Калужская область", True), ("Кировская область", False)],
)
async def test_district_verified_by_original_address(region: str, accepted: bool) -> None:
    """Различает одноимённые города по области в оригинальном объявлении."""
    html = CARD.replace(
        "</body>",
        '<div id="item-view-address"><h2>Расположение</h2>'
        f"<div><span>{region}, г. Киров, ул. Мира, 1</span></div></div></body>",
    )
    car = parse_avito_listing(Selector(html), page_url=URL)
    assert matches(car, CarSearchFilters(city="ЦФО")) is accepted
    if accepted:
        assert (await confirm_offer_location(car, "ЦФО", None)).city == "Киров"
    else:
        with pytest.raises(ListingExcluded, match="Город"):
            await confirm_offer_location(car, "ЦФО", None)


@pytest.mark.parametrize("requested_city", ["Москва", None])
async def test_gallery_city_cannot_confirm_offer_address(requested_city: str | None) -> None:
    """Запрещает КП по подписи фото без блока расположения даже при подборе по России."""
    car = parse_avito_listing(Selector(CARD), page_url=URL)
    with pytest.raises(ListingExcluded, match="подтвердить адрес"):
        await confirm_offer_location(car, requested_city, None)


def test_slide_urls_are_validated_and_deduplicated() -> None:
    """Ссылки из живой галереи проверяются так же, как ссылки из разметки."""
    car = parse_avito_listing(
        Selector(CARD),
        page_url=URL,
        gallery_urls=[PHOTO, PHOTO, "http://10.img.avito.st/bad", "https://img.avito.st.evil/x"],
    )
    assert car.photos == [PHOTO]


def test_video_posters_do_not_return_through_other_sources() -> None:
    """Исключает обложки из всех источников, сохраняя порядок обычных фотографий."""
    html = CARD.replace(
        "</head>",
        f"""
        <meta property="og:image" content="{PHOTO}-player">
        <script type="application/ld+json">
        {{"@type":"Product","image":["{PHOTO}-live","{PHOTO}-preview","{PHOTO}-side",
          {{"@type":"VideoObject","thumbnailUrl":"{PHOTO}-duplicate"}},"{PHOTO}-duplicate"],
          "video":{{"@type":"VideoObject","thumbnailUrl":["{PHOTO}-json"]}}}}
        </script></head>""",
    ).replace(
        '<div data-marker="item-view/main-gallery">',
        f"""<div data-marker="item-view/main-gallery">
        <div data-marker="video-preview"><img src="{PHOTO.removeprefix("https:")}-preview"></div>
        <video poster="{PHOTO}-player"></video>
        <img src="{PHOTO}-json">""",
    )
    listing = parse_avito_listing(
        Selector(html),
        page_url=URL,
        gallery_urls=[PHOTO, PHOTO + "-preview", PHOTO + "-player"],
        video_urls=[PHOTO + "-live"],
    )
    assert listing.photos == [PHOTO, PHOTO + "-side"]


def test_avito_thumbnail_is_not_a_cover(monkeypatch: pytest.MonkeyPatch) -> None:
    """Миниатюра из галереи не подменяет крупное фото на обложке."""
    data = BytesIO()
    Image.new("RGB", (150, 110)).save(data, "JPEG")
    monkeypatch.setattr("app.documents.photos.download_photo", lambda *_: data.getvalue())
    assert proposal_photo([PHOTO]) is None
    data = BytesIO()
    Image.new("RGB", (920, 690)).save(data, "JPEG")
    assert proposal_photo([PHOTO])


def test_wrong_card_and_missing_facts_are_rejected() -> None:
    """Не выдаёт КП по другой карточке и не угадывает автомобиль по адресу."""
    with pytest.raises(InvalidListing):
        parse_avito_listing(Selector(CARD.replace("8219686430", "8219686431")), page_url=URL)
    with pytest.raises(InvalidListing):
        parse_avito_listing(Selector("<h1>Похожие объявления</h1>"), page_url=URL)


def test_monthly_payment_is_not_a_car_price() -> None:
    """Сохраняет возможность ручной цены без подстановки кредитного платежа."""
    page = Selector(
        '<h1>BMW X5, 2021</h1><span data-marker="item-view/item-price">35 000 ₽/мес.</span>'
    )
    assert parse_avito_listing(page, page_url=URL).price == 0


def test_unconditional_price_and_odometer() -> None:
    """Использует полную цену и отличает пробег электромобиля от запаса хода."""
    page = Selector("""
        <h1>BYD Seal, 2024, 12 300 км</h1>
        <div data-marker="item-view/item-price-container">
          <span data-marker="item-view/item-price">3 000 000 ₽</span>
          <div>Цена без скидки</div><span>3 500 000 ₽</span>
        </div>
        <div data-marker="item-view/item-params"><ul><li>Запас хода: 550 км</li></ul></div>
    """)
    car = parse_avito_listing(page, page_url=URL)
    assert car.mileage_km == 12300
    assert car.price == Decimal("3500000")


def test_structured_vehicle_data() -> None:
    """Принимает микроразметку нужной карточки и игнорирует вложенный список рекомендаций."""
    page = Selector("""
        <script type="application/ld+json">
        {"@graph": [
          {"@type": "ItemList", "itemListElement": [{"@type":"Car","name":"BMW X5"}]},
          {"@type": "Car", "brand": {"name": "Aston Martin"}, "model": "DBX",
           "vehicleModelDate": "2026", "offers": {"price": 43046600, "priceCurrency": "RUB"},
           "mileageFromOdometer": {"value": 150, "unitCode": "KMT"}}
        ]}
        </script>
    """)
    car = parse_avito_listing(page, page_url=URL)
    assert (car.brand, car.model, car.year, car.mileage_km) == ("Aston Martin", "DBX", 2026, 150)
    assert car.price == Decimal("43046600")


def mock_browser_session(
    monkeypatch: pytest.MonkeyPatch,
    html: str,
    status: int = 200,
) -> MagicMock:
    """Подменяет только браузер, оставляя настоящий ответ и селекторы Scrapling."""
    factory = MagicMock()
    session = factory.return_value
    session.fetch.return_value = Response(URL, html, status, "", {}, {}, {})
    monkeypatch.setattr("app.providers.avito.StealthySession", factory)
    return factory


@pytest.mark.parametrize(
    ("method", "kind", "target", "allowed"),
    [
        ("GET", "image", "https://www.avito.ru/captcha/bg.png", True),
        ("POST", "fetch", "https://www.avito.ru/web/5/firewallCaptcha/get", True),
        ("POST", "fetch", "https://www.avito.ru/web/3/firewallPow/get", True),
        ("POST", "fetch", "https://www.avito.ru/web/3/firewallPow/verify", True),
        ("GET", "script", "https://gcaptcha4.geetest.com/load?lang=ru", True),
        ("GET", "script", "https://gcaptcha4.geevisit.com/load", True),
        ("GET", "script", "https://gcaptcha4.gsensebot.com/load", True),
        ("GET", "image", "https://static.geetest.com/puzzle/bg.png", True),
        ("GET", "script", "https://static.geevisit.com/v4/bypass.js", True),
        ("GET", "image", "https://example.org/captcha/bg.png", False),
        ("GET", "script", "https://gcaptcha4.geetest.com.example.org/load", False),
        ("GET", "script", "http://gcaptcha4.geetest.com/load", False),
        ("GET", "document", "https://static.geetest.com/puzzle/", False),
        ("GET", "script", "https://gcaptcha4.geetest.com/other", False),
        ("POST", "fetch", "https://www.avito.ru/web/5/firewallCaptcha/other", False),
        ("POST", "fetch", "https://static.geetest.com/web/5/firewallCaptcha/get", False),
        ("POST", "document", "https://www.avito.ru/web/5/firewallCaptcha/get", False),
    ],
)
def test_route_allows_avito_puzzle_resources(
    method: str,
    kind: str,
    target: str,
    allowed: bool,
) -> None:
    """Фильтр пропускает загрузку пазла, сохраняя запрет чужих хостов, переходов и записей."""
    url = "https://www.avito.ru/rossiya/avtomobili?q=BMW+X5"
    route = MagicMock(spec=Route)
    route.request.url = target
    route.request.method = method
    route.request.resource_type = kind
    route_listing_request(route, url)
    assert (route.continue_.called, route.abort.called) == (allowed, not allowed)


async def test_profile_and_proxy_reused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Передаёт один профиль и прокси двум загрузкам и переиспользует браузер."""
    factory = mock_browser_session(monkeypatch, CARD)
    settings = Settings(
        avito_proxy_server="http://proxy.example.org:8080",
        avito_proxy_username="user",
        avito_proxy_password=SecretStr("test"),
        avito_browser_profile_path=tmp_path,
    )
    provider = AvitoProvider(settings)
    try:
        for _ in range(2):
            car = await provider.get_listing_by_url(URL + "?context=x")
            assert car.source_url == URL
        session = factory.return_value
        assert factory.call_count == 1
        assert session.fetch.call_count == 2
        assert all(call.kwargs["page_action"] for call in session.fetch.call_args_list)
        assert session.close.call_count == 0
        assert factory.call_args.kwargs["user_data_dir"] == str(tmp_path)
        assert factory.call_args.kwargs["proxy"] == {
            "server": settings.avito_proxy_server,
            "username": "user",
            "password": "test",
        }
        assert "proxy" not in factory.call_args.kwargs["additional_args"]
        assert factory.call_args.kwargs["retries"] == 1
    finally:
        await provider.aclose()
    factory.return_value.close.assert_called_once()


@pytest.mark.parametrize("proxy_server", ["", "http://proxy.example.org:8080"])
async def test_manual_check_waits_for_card_in_worker_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    proxy_server: str,
) -> None:
    """Ручная проверка ждёт карточку и исключает из прокси только ресурсы GeeTest."""
    factory = mock_browser_session(monkeypatch, "<title>Доступ ограничен</title>", 429)
    session = factory.return_value
    tab = session.context.new_page.return_value
    tab.url = URL
    tab.content.return_value = CARD
    settings = Settings(
        avito_proxy_server=proxy_server,
        avito_proxy_username="user",
        avito_proxy_password=SecretStr("test"),
        avito_browser_profile_path=tmp_path,
        avito_wayland=True,
    )
    provider = AvitoProvider(settings)
    try:
        car = await provider.get_listing_by_url(URL + "?context=x", manual_check=wait_for_listing)
    finally:
        await provider.aclose()
    assert car.model == "DBX"
    assert factory.call_args.kwargs["headless"] is False
    assert factory.call_args.kwargs["user_data_dir"] == str(tmp_path)
    assert "--ozone-platform=wayland" in factory.call_args.kwargs["extra_flags"]
    proxy = factory.call_args.kwargs["additional_args"].get("proxy")
    if proxy_server:
        assert proxy["server"] == proxy_server
        assert (proxy["username"], proxy["password"]) == ("user", "test")
        assert set(proxy["bypass"].split(",")) == {
            "gcaptcha4.geetest.com",
            "gcaptcha4.geevisit.com",
            "gcaptcha4.gsensebot.com",
            "static.geetest.com",
            "static.geevisit.com",
        }
    else:
        assert proxy is None
    tab.goto.assert_called_once_with(URL, wait_until="commit", timeout=45_000)
    tab.locator.return_value.first.wait_for.assert_called_once_with(
        state="visible", timeout=180_000
    )
    session.fetch.assert_not_called()
    session.close.assert_called_once()


async def test_manual_check_rejects_another_page(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Переход на другое объявление не подтверждает доступ к исходному автомобилю."""
    factory = mock_browser_session(monkeypatch, CARD)
    tab = factory.return_value.context.new_page.return_value
    tab.url = URL.replace("8219686430", "8219686431")
    settings = Settings(avito_proxy_server="", avito_browser_profile_path=tmp_path)
    provider = AvitoProvider(settings)
    try:
        with pytest.raises(InvalidListing, match="другая карточка"):
            await provider.get_listing_by_url(URL, manual_check=wait_for_listing)
    finally:
        await provider.aclose()
    tab.content.assert_not_called()
    factory.return_value.close.assert_called_once()


@pytest.mark.parametrize(
    ("status", "html", "error"),
    [
        (429, "<h1>Ограничение</h1>", AvitoAccessRestricted),
        (439, "<h1>Нужна небольшая проверка браузера</h1>", AvitoAccessRestricted),
        (200, "<title>Доступ ограничен: проблема с IP</title>", AvitoAccessRestricted),
        (404, "<h1>Не найдено</h1>", ProviderRequestRejected),
        (200, "<h1>Объявление не посмотреть</h1><p>Объявление закрыто.</p>", ListingExcluded),
        (503, "<h1>Сервис недоступен</h1>", ProviderUnavailable),
    ],
)
async def test_browser_failures(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    status: int,
    html: str,
    error: type[ProviderUnavailable | ListingExcluded],
) -> None:
    """Различает запрет, удаление и временный отказ до разбора характеристик."""
    factory = mock_browser_session(monkeypatch, html, status)
    provider = AvitoProvider(
        Settings(
            avito_proxy_server="",
            avito_browser_profile_path=tmp_path,
            avito_session_idle_seconds=0,
            browser_headless=True,
        )
    )
    try:
        with pytest.raises(error) as failure:
            await provider.get_listing_by_url(URL)
        assert type(failure.value) is error
        if isinstance(failure.value, AvitoAccessRestricted):
            assert failure.value.status_code == status
            # Первая сессия закрывается, вторая пробует проверку в видимом браузере.
            assert factory.return_value.close.call_count == 2
            assert factory.call_args_list[1].kwargs["headless"] is False
        else:
            factory.return_value.close.assert_called_once()
    finally:
        await provider.aclose()


async def test_restriction_is_solved_in_visible_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """После ограничения проходит проверку в видимом браузере и оставляет его тёплым."""
    factory = mock_browser_session(monkeypatch, CARD)
    session = factory.return_value
    session.fetch.side_effect = [
        Response(URL, "<h1>Ограничение</h1>", 429, "", {}, {}, {}),
        Response(URL, CARD, 200, "", {}, {}, {}),
        Response(URL, CARD, 200, "", {}, {}, {}),
    ]
    settings = Settings(
        avito_proxy_server="",
        avito_browser_profile_path=tmp_path,
        browser_headless=True,
    )
    provider = AvitoProvider(settings)
    try:
        car = await provider.get_listing_by_url(URL)
        assert car.model == "DBX"
        car = await provider.get_listing_by_url(URL)
    finally:
        await provider.aclose()
    assert car.model == "DBX"
    assert [call.kwargs["headless"] for call in factory.call_args_list] == [True, False]
    for call in factory.call_args_list:
        assert call.kwargs["user_data_dir"] == str(tmp_path)
    # Вторая загрузка переиспользует видимую сессию после успешной проверки.
    assert session.fetch.call_count == 3
    assert session.close.call_count == 2


async def test_solved_card_ignores_stale_restriction_status(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """После проверки карточка принимается, даже если статус остался от её страницы."""
    factory = mock_browser_session(monkeypatch, CARD)
    session = factory.return_value
    session.fetch.side_effect = [
        Response(URL, "<h1>Ограничение</h1>", 429, "", {}, {}, {}),
        Response(URL, CARD, 429, "", {}, {}, {}),
    ]
    settings = Settings(
        avito_proxy_server="",
        avito_browser_profile_path=tmp_path,
        avito_session_idle_seconds=0,
        browser_headless=True,
    )
    provider = AvitoProvider(settings)
    try:
        car = await provider.get_listing_by_url(URL)
    finally:
        await provider.aclose()
    assert car.model == "DBX"


@pytest.mark.skipif(not os.getenv("TEST_PROFILE_CHROMIUM"), reason="Нужен тестовый Chromium")
async def test_scrapling_persistent_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Проверяет галерею, опции и сохранение cookie между запусками Chrome."""
    monkeypatch.setenv("SCRAPLING_EXECUTABLE_PATH", os.environ["TEST_PROFILE_CHROMIUM"])
    cookies: list[set[str]] = []
    gallery = f"""
        <ul role="listbox"></ul>
        <div id="gallery-slider"><img src="{PHOTO}0"></div>
        <meta property="og:image" content="{PHOTO}-poster">
        <script>
        document.cookie = 'session_test=warm; Path=/; Secure';
        const list = document.querySelector('[role="listbox"]');
        for (let i = 0; i < 9; i++) {{
            const option = document.createElement('li');
            option.setAttribute('role', 'option');
            option.setAttribute('aria-selected', String(i === 0));
            if (i === 1) option.setAttribute('aria-label', 'Смотреть видео');
            option.innerHTML = '<button><img src="{PHOTO}-thumb' + i + '"></button>';
            option.querySelector('button').onclick = () => {{
                list.querySelector('[aria-selected=true]').setAttribute('aria-selected', 'false');
                option.setAttribute('aria-selected', 'true');
                const image = document.querySelector('#gallery-slider img');
                image.src = '{PHOTO}' + (i === 1 ? '-poster' : i - 1);
            }};
            list.append(option);
        }}
        </script>
    """
    html = CARD.replace(
        '<div data-marker="item-view/main-gallery">',
        '<div data-marker="item-view/main-gallery">' + gallery,
    ).replace(
        "</body>",
        """
        <section>
          <h2>Дополнительные опции</h2>
          <ul><li data-marker="item-view/item-advanced-params-group">
            <div data-marker="item-view/item-advanced-params-group-title">Салон</div>
            <ul data-marker="item-view/item-advanced-params-group-list"><li>Кожаный руль</li></ul>
          </li></ul>
          <button onclick="setTimeout(() => document.querySelector('dialog').showModal(), 150)">
            Все опции
          </button>
        </section>
        <section><h2>Стоимость владения</h2><p>ОСАГО</p></section>
        <dialog>
          <h2>Дополнительные опции</h2>
          <ul>
            <li data-marker="item-view/item-advanced-params-group">
              <div data-marker="item-view/item-advanced-params-group-title">Салон</div>
              <ul data-marker="item-view/item-advanced-params-group-list"><li>Кожаный руль</li></ul>
            </li>
            <li data-marker="item-view/item-advanced-params-group">
              <div data-marker="item-view/item-advanced-params-group-title">Обогрев</div>
              <ul data-marker="item-view/item-advanced-params-group-list">
                <li>Передних сидений</li>
              </ul>
            </li>
            <li data-marker="item-view/item-advanced-params-group">
              <div data-marker="item-view/item-advanced-params-group-title">Электропривод</div>
              <ul data-marker="item-view/item-advanced-params-group-list">
                <li>Передних сидений</li><li>Зеркал</li>
              </ul>
            </li>
          </ul>
          <button>Закрыть</button>
        </dialog>
        </body>
        """,
    )

    def serve(route: Route, url: str) -> None:
        """Отвечает только на запрос объявления, без сетевого обращения к Авито."""
        if route.request.url != url:
            route.abort()
            return
        cookies.append(set((route.request.header_value("cookie") or "").split("; ")) - {""})
        route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            headers={"Set-Cookie": "profile_test=saved; Max-Age=600; Path=/; Secure"},
            body=html,
        )

    monkeypatch.setattr("app.providers.avito.route_listing_request", serve)
    settings = Settings(
        avito_proxy_server="",
        avito_browser_profile_path=tmp_path,
        browser_headless=True,
        avito_session_idle_seconds=300,
    )
    for request_count in (2, 1):
        provider = AvitoProvider(settings)
        try:
            for _ in range(request_count):
                car = await provider.get_listing_by_url(URL)
                assert car.model == "DBX"
                assert car.photos == [f"{PHOTO}{i}" for i in range(8)]
                assert car.equipment == [
                    "Обогрев руля",
                    "Кожаный руль",
                    "Обогрев передних сидений",
                    "Электропривод передних сидений",
                    "Электропривод зеркал",
                ]
        finally:
            await provider.aclose()
    assert cookies == [
        set(),
        {"profile_test=saved", "session_test=warm"},
        {"profile_test=saved"},
    ]


async def test_visible_browser_keeps_session_during_verification(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Сохраняет сессионные cookies, если для проверки уже открыт видимый браузер."""
    factory = mock_browser_session(monkeypatch, CARD)
    session = factory.return_value
    session.fetch.side_effect = [
        Response(URL, "<title>Доступ ограничен</title>", 429, "", {}, {}, {}),
        Response(URL, CARD, 200, "", {}, {}, {}),
    ]
    provider = AvitoProvider(
        Settings(
            browser_headless=False,
            avito_browser_profile_path=tmp_path,
            avito_session_idle_seconds=300,
        ),
    )
    try:
        assert (await provider.get_listing_by_url(URL)).model == "DBX"
        factory.assert_called_once()
        session.close.assert_not_called()
    finally:
        await provider.aclose()
    session.close.assert_called_once()


async def test_warm_profile_locked_until_idle_close(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Освобождает профиль по лимиту страниц и после простоя следующей сессии."""
    factory = mock_browser_session(monkeypatch, CARD)
    provider = AvitoProvider(
        Settings(
            avito_browser_profile_path=tmp_path,
            avito_session_idle_seconds=1,
            browser_session_max_pages=2,
        ),
    )
    try:
        await provider.get_listing_by_url(URL)
        with pytest.raises(ProviderUnavailable, match="занят"):
            async with lock_browser_profile(str(tmp_path), timeout_seconds=0):
                pytest.fail("Браузер ещё открыт")
        await provider.get_listing_by_url(URL)
        async with lock_browser_profile(str(tmp_path), timeout_seconds=0):
            factory.return_value.close.assert_called_once()
        assert (await provider.get_listing_by_url(URL)).source_url == URL
        async with lock_browser_profile(str(tmp_path), timeout_seconds=3):
            assert factory.return_value.close.call_count == 2
    finally:
        await provider.aclose()


async def test_browser_failure_releases_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """После сбоя загрузки другой процесс сразу может занять профиль."""
    factory = mock_browser_session(monkeypatch, CARD)
    factory.return_value.fetch.side_effect = OSError("сбой браузера")
    provider = AvitoProvider(Settings(avito_browser_profile_path=tmp_path))
    try:
        with pytest.raises(ProviderUnavailable):
            await provider.get_listing_by_url(URL)
        async with lock_browser_profile(str(tmp_path), timeout_seconds=0):
            factory.return_value.close.assert_called_once()
    finally:
        await provider.aclose()


async def test_mail_card_deadline_preserves_busy_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Поиск отклоняет медленную карточку до завершения потока и не переиспользует её ответ."""
    factory = mock_browser_session(monkeypatch, CARD)
    original = parse_avito_listing(Selector(CARD), page_url=URL)
    candidate = original.model_copy(update={"source": "avtonika"})
    started = asyncio.Event()
    finish = threading.Event()
    loop = asyncio.get_running_loop()

    def blocked_read(url: str) -> CarListing:
        """Имитирует синхронный браузер, который не прерывается по отмене корутины."""
        loop.call_soon_threadsafe(started.set)
        assert finish.wait(timeout=5)
        return original

    provider = AvitoProvider(
        Settings(avito_browser_profile_path=tmp_path, avito_session_idle_seconds=0),
        listing_timeout=0.2,
    )
    try:
        with monkeypatch.context() as patch:
            patch.setattr(provider.browser, "fetch_listing", blocked_read)
            async with asyncio.timeout(2):
                with pytest.raises(ListingExcluded, match="подтвердить адрес"):
                    await confirm_offer_location(candidate, None, provider.get_listing_by_url)
                assert started.is_set()
                with pytest.raises(ProviderUnavailable, match="срок чтения"):
                    await provider.get_listing_by_url(URL)
                with pytest.raises(ProviderUnavailable, match="занят"):
                    async with lock_browser_profile(str(tmp_path), timeout_seconds=0):
                        pytest.fail("Профиль занят медленной загрузкой")
        finish.set()
        async with lock_browser_profile(str(tmp_path), timeout_seconds=2):
            pass
        assert (await provider.get_listing_by_url(URL)).source_url == URL
        factory.return_value.close.assert_called_once()
    finally:
        finish.set()
        await provider.aclose()


async def test_cancelled_request_holds_profile_until_browser_stops(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Отмена ручной проверки не отдаёт второму процессу ещё открытый профиль."""
    factory = mock_browser_session(monkeypatch, CARD)
    tab = factory.return_value.context.new_page.return_value
    tab.url = URL
    tab.content.return_value = CARD
    provider = AvitoProvider(Settings(avito_browser_profile_path=tmp_path))
    started = asyncio.Event()
    finish = threading.Event()
    loop = asyncio.get_running_loop()

    def wait_for_user(page: Page) -> None:
        """Удерживает вкладку до разрешения завершить ручную проверку."""
        loop.call_soon_threadsafe(started.set)
        assert finish.wait(timeout=5)

    request = asyncio.create_task(provider.get_listing_by_url(URL, manual_check=wait_for_user))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        request.cancel()
        await asyncio.sleep(0)
        with pytest.raises(ProviderUnavailable, match="занят"):
            async with lock_browser_profile(str(tmp_path), timeout_seconds=0):
                pytest.fail("Ручная проверка не завершена")
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await request
        async with lock_browser_profile(str(tmp_path), timeout_seconds=0):
            factory.return_value.close.assert_called_once()
    finally:
        finish.set()
        await provider.aclose()


@pytest.mark.parametrize("value", ["0", "6", "abc"])
def test_check_attempts_reject_invalid_settings(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    """Отклоняет неверный лимит до запуска браузера."""
    monkeypatch.setenv("AVITO_CHECK_ATTEMPTS", value)
    with pytest.raises(ValidationError, match="avito_check_attempts"):
        Settings()


def test_verification_button_blocks_access() -> None:
    """Кнопка проверки означает ограничение даже без текста блокировки."""
    page = MagicMock(spec=Page)
    frame = MagicMock()
    button = MagicMock()
    button.count.return_value = 1
    button.is_visible.return_value = True
    frame.get_by_text.return_value.first = button
    frame.locator.return_value.first.count.return_value = 0
    page.frames = [frame]
    page.title.return_value = ""
    page.locator.return_value.inner_text.return_value = ""

    check = AvitoCheck()
    assert check.is_check_required(page)
    assert check.is_access_restricted(page)


@pytest.mark.parametrize(
    ("outcomes", "success"),
    [
        ([CheckOutcome.PASSED], True),
        ([CheckOutcome.NEXT_PUZZLE, CheckOutcome.PASSED], True),
        ([CheckOutcome.NEXT_PUZZLE, CheckOutcome.NEXT_PUZZLE], False),
        ([CheckOutcome.STOP], False),
    ],
)
def test_check_attempts_per_listing(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    outcomes: list[CheckOutcome],
    success: bool,
    tmp_path: Path,
) -> None:
    """Проверка завершается при успехе, отказе или исчерпании лимита из окружения."""
    monkeypatch.setenv("AVITO_CHECK_ATTEMPTS", "2")
    caplog.set_level(logging.INFO, logger="app.providers.avito_check.solver")
    attempt = MagicMock(side_effect=outcomes)
    monkeypatch.setattr(AvitoCheck, "try_puzzle_once", attempt)
    monkeypatch.setattr(AvitoCheck, "is_access_restricted", MagicMock(return_value=True))
    monkeypatch.setattr(AvitoCheck, "click_verification_button", MagicMock(return_value=True))
    wait = MagicMock(return_value=True)
    monkeypatch.setattr(AvitoCheck, "wait_for_puzzle", wait)
    monkeypatch.setattr(
        "app.providers.avito_check.solver.screenshot_path",
        lambda provider: tmp_path / f"{provider}.png",
    )
    browser = AvitoBrowser(Settings())
    page = MagicMock(spec=Page)
    page.screenshot.side_effect = OSError("Screenshot unavailable")
    assert browser.check_access(page) is success
    assert attempt.call_count == wait.call_count == len(outcomes)
    assert f"Попытка проверки Авито {len(outcomes)} из 2" in caplog.messages


def test_puzzle_distance_when_piece_extends_past_window() -> None:
    """Деталь у края окна не должна останавливать проверку из-за отрицательного crop."""
    image = np.full((201, 302, 3), 170, dtype=np.uint8)
    pattern = np.full((80, 80, 3), 170, dtype=np.uint8)
    cv2.rectangle(pattern, (15, 18), (43, 40), (20, 20, 20), 2)
    cv2.circle(pattern, (52, 55), 11, (40, 40, 40), 2)
    image[30:110, :80] = pattern
    image[30:110, 140:220] = pattern
    encoded, buffer = cv2.imencode(".png", image)
    assert encoded
    window, piece, frame = MagicMock(), MagicMock(), MagicMock()
    frame.locator.side_effect = [window, piece]
    window.first = window
    piece.first = piece
    window.count.return_value = piece.count.return_value = 1
    window.is_visible.return_value = True
    window.bounding_box.return_value = {"x": 10, "y": 10, "width": 302, "height": 201}
    piece.bounding_box.return_value = {"x": 6, "y": 40, "width": 80, "height": 80}
    window.screenshot.return_value = buffer.tobytes()
    page = MagicMock(spec=Page)
    page.frames = [frame]

    assert AvitoCheck().estimate_slider_distance(page) == pytest.approx(140, abs=2)


def test_gallery_starts_with_selected_slide() -> None:
    """В циклической галерее главным остаётся первый кадр, а не его левый сосед."""
    page = MagicMock(spec=Page)
    page.url = URL
    gallery = page.locator.return_value.first
    options, slides = MagicMock(), MagicMock()
    gallery.locator.side_effect = [slides, options]
    options.count.return_value = 4
    options.nth.return_value.get_attribute.return_value = "true"
    slides.evaluate_all.side_effect = [
        ["wheel", "front", "side"],
        ["front", "side", "rear"],
        ["side", "rear", "wheel"],
        ["rear", "wheel", "front"],
    ]
    urls: list[str] = []
    collect_gallery_photos(page, url=URL, urls=urls)
    assert urls == ["front", "side", "rear", "wheel"]


def test_gallery_removes_neighbor_after_video_is_selected() -> None:
    """Убирает обложку, которую удалось опознать лишь при открытии соседнего слайда."""
    page = MagicMock(spec=Page)
    page.url = URL
    options, slides = MagicMock(), MagicMock()
    page.locator.return_value.first.locator.side_effect = [slides, options]
    options.count.return_value = 3
    options.nth.return_value.get_attribute.return_value = "true"
    slides.evaluate_all.side_effect = [
        ["rear", "front", "poster"],
        ["front", {"poster": "poster"}, "rear"],
        ["poster", "rear", "front"],
    ]
    urls: list[str] = []
    videos: list[str] = []
    collect_gallery_photos(page, url=URL, urls=urls, video_urls=videos)
    assert urls == ["front", "rear"]
    assert videos == ["poster"]
