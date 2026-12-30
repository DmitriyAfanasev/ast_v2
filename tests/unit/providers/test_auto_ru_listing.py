import json
from decimal import Decimal

import pytest
from app.domain.seller_type import SellerType, seller_type
from app.parsers.auto_ru import parse_auto_ru_html, validate_listing_url
from support.auto_ru import DETAIL_HTML, URL
from support.auto_ru_pages import SCREENSHOT_HTML, SEARCH_HTML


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


def test_undiscounted_visible_price_overrides_jsonld():
    url = "https://auto.ru/cars/used/sale/bmw/x5/1160474816-cdb175de/"
    html = (
        DETAIL_HTML
        + """<div class="PriceUsedOfferNew-x">
        <span>от 2 400 000 ₽</span><span>2 800 000 ₽ без скидок</span></div>"""
    )
    car = next(car for car in parse_auto_ru_html(html, page_url=url) if car.source_url == url)
    assert car.price == 2_800_000
