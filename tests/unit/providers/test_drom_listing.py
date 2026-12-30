import httpx
import pytest
from app.domain.schemas import CarSearchFilters
from app.domain.seller_type import SellerType, seller_type
from app.parsers.drom import DromListingClosed, parse_drom_html, validate_listing_url
from app.providers.base import matches
from app.providers.drom import DromProvider
from app.services.offer_selection import score_listing
from support.drom import PHOTO, SEARCH_SPECS, SPECS, URL, ld, vehicle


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
