from decimal import Decimal
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

import pytest
from app.documents.photos import proposal_photo
from app.domain.errors import InvalidListing, ListingExcluded
from app.domain.schemas import CarSearchFilters
from app.domain.seller_type import SellerType, seller_type
from app.parsers.avito import build_search_url, parse_avito_listing, validate_listing_url
from app.providers.base import (
    matches,
)
from app.providers.codex_search import CodexSearchProvider
from app.quotes.links import resolve_link
from app.services.offer_location import confirm_offer_location
from PIL import Image
from scrapling import Selector
from support.avito import CARD, PHOTO, URL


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
