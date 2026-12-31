from decimal import Decimal
from io import BytesIO

import pytest
from app.documents import offer
from app.documents.offer import (
    display_model,
    display_vehicle,
    hero_trim,
    proposal_features,
    proposal_photos,
    render_offer,
)
from app.domain.offer_calculation import VatStatus
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.models import OfferCandidate
from app.parsers.auto_ru import parse_auto_ru_html
from app.providers.model_routes import catalog_search_path
from app.quotes.models import QuoteBranding
from app.services.photo_review import ReviewedPhotos
from PIL import Image
from pypdf import PdfReader
from support.pdf import sample_photo

pytestmark = [
    pytest.mark.usefixtures("offline_engine_catalog"),
    pytest.mark.filterwarnings("error::DeprecationWarning:weasyprint.urls"),
]


def test_offer_renders_exact_manual_price_without_seller_vat():
    listing = CarListing(
        source="drom",
        external_id="1",
        brand="Audi",
        model="A5",
        price=1000000,
        currency="RUB",
        country="RU",
    )
    pdf = render_offer(
        OfferCandidate(listing, VatStatus.EXCLUDED, Decimal(0)),
        Decimal("6212345.57"),
        [sample_photo()],
        fixed_price=True,
    )
    cover = " ".join(PdfReader(BytesIO(pdf)).pages[0].extract_text().split())
    assert "6 212 345,57 ₽" in cover
    assert "предварительная" in cover.casefold()
    assert "предварительная цена" not in cover.casefold()
    assert "НДС" not in cover


def test_offer_uses_listing_photos(monkeypatch: pytest.MonkeyPatch) -> None:
    image = BytesIO()
    Image.new("RGB", (40, 40), "red").save(image, "JPEG")
    calls = []

    def photo(urls: list[str]) -> bytes:
        calls.extend(urls)
        return image.getvalue()

    monkeypatch.setattr(offer, "proposal_photo", photo)
    listing = CarListing(
        source="test",
        external_id="1",
        brand="Audi",
        model="A5",
        price=1000000,
        currency="RUB",
        country="RU",
        mileage_km=54,
        photos=["https://example.com/one.jpg", "https://example.com/two.jpg"],
    )
    pdf = render_offer(
        OfferCandidate(listing, VatStatus.UNKNOWN, Decimal(0)),
        Decimal(1420000),
        proposal_photos(listing.photos),
    )
    assert len(calls) == 2
    assert len(PdfReader(BytesIO(pdf)).pages[0].images) >= 2


def test_photo_order_fills_failed_slots_with_available_photos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.documents.offer.proposal_photo",
        lambda urls: None if urls[0] in {"0", "2"} else urls[0].encode(),
    )
    assert proposal_photos([str(i) for i in range(8)]) == [
        b"1",
        b"3",
        b"4",
        b"5",
        b"6",
        b"7",
    ]


def test_offer_has_key_vehicle_fields_on_one_page() -> None:
    """Сохраняет характеристики автомобиля на обложке и пропускает приложение."""
    listing = CarListing(
        source="test",
        external_id="1",
        brand="BMW",
        model="X3",
        price=8990000,
        currency="RUB",
        country="RU",
        fuel_type="petrol",
        extra={
            "equipment_display": "Premium M Sport",
            "attributes": {"Кузов": "внедорожник", "Руль": "левый", "Привод": "полный"},
            "catalog_specs": {"Колёсная база": "2975 мм", "Клиренс": "214 мм"},
        },
    )
    pdf = render_offer(
        OfferCandidate(listing, VatStatus.INCLUDED, Decimal(0)),
        Decimal(9190000),
        [sample_photo()],
    )
    pages = PdfReader(BytesIO(pdf)).pages
    assert len(pages) == 1
    cover = " ".join(pages[0].extract_text().split())
    assert "Premium M Sport" in cover and "внедорожник" in cover
    assert "Привод Полный" in cover
    assert "Руль" not in cover and "левый" not in cover
    assert "Колёсная база" not in cover and "Клиренс" not in cover


@pytest.mark.parametrize("branding", [QuoteBranding.AST, QuoteBranding.ANONYMOUS])
def test_offer_shows_only_country_with_new_condition_and_equipment(branding: QuoteBranding) -> None:
    """Проверяет, что обе версии КП скрывают город и сохраняют характеристики машины."""
    listing = CarListing(
        source="test",
        external_id="1",
        brand="BMW",
        model="X3",
        price=8990000,
        currency="RUB",
        country="RU",
        city="Самара",
        fuel_type="petrol",
        equipment=["Диски R20", "Панорамная крыша", "Камера кругового обзора 360°"],
        extra={"vehicle_condition": "new", "attributes": {"Привод": "полный"}},
    )
    assert proposal_features(listing)[:2] == [
        "Панорамная крыша",
        "Камера кругового обзора 360°",
    ]
    pdf = render_offer(
        OfferCandidate(listing, VatStatus.INCLUDED, Decimal(0)),
        Decimal(9190000),
        [sample_photo()],
        branding=branding,
    )
    pages = PdfReader(BytesIO(pdf)).pages
    assert len(pages) == 1
    cover = pages[0].extract_text()
    text = "".join(cover.split()).casefold()
    assert "россия" in text and "местоположение" in text
    assert "самара" not in text and "рф" not in text
    assert "Новый" in cover and "Привод Полный" in " ".join(cover.split())
    assert "Диски R20" in cover and "Панорамная крыша" in cover
    assert "Автомобиль по данным объявления" not in " ".join(cover.split())


@pytest.mark.parametrize(
    "listed, inferred, expected",
    [
        ((None, None), ("black", "beige"), ("Чёрный", "Бежевый")),
        (("white", "коричневый"), ("black", "beige"), ("Белый", "Коричневый")),
        (("Не указано", "—"), (None, None), (None, None)),
    ],
)
def test_offer_uses_reported_or_photo_colors_and_omits_unknown_colors(listed, inferred, expected):
    listing = CarListing(
        source="test",
        external_id="1",
        brand="BMW",
        model="X3",
        price=100,
        currency="RUB",
        country="RU",
        fuel_type="petrol",
        color=listed[0],
        extra={"attributes": {"Цвет салона": listed[1]}},
    )
    photos = ReviewedPhotos([sample_photo()], body_color=inferred[0], interior_color=inferred[1])
    pdf = render_offer(
        OfferCandidate(listing, VatStatus.UNKNOWN, Decimal(0)),
        Decimal(120),
        photos,
    )
    cover = " ".join(PdfReader(BytesIO(pdf)).pages[0].extract_text().split())
    if expected[0]:
        assert expected[0].casefold() in cover.casefold()
        assert f"Цвет салона {expected[1]}" in cover
    else:
        assert "Цвет салона" not in cover
        assert "НЕ УКАЗАНО" not in cover
    assert "по фото" not in cover.casefold()


def test_offer_omits_unknown_trim_and_does_not_repeat_photos(monkeypatch) -> None:
    rendered_html = []
    html_class = offer.HTML

    def capture_html(*args, **kwargs):
        rendered_html.append(kwargs["string"])
        return html_class(*args, **kwargs)

    monkeypatch.setattr(offer, "HTML", capture_html)
    image = BytesIO()
    Image.new("RGB", (40, 40), "red").save(image, "JPEG")
    second = BytesIO()
    Image.new("RGB", (40, 40), "blue").save(second, "JPEG")
    listing = CarListing(
        source="drom",
        external_id="1",
        brand="BMW",
        model="X5",
        price=13950000,
        currency="RUB",
        country="RU",
        city="Екатеринбург",
        transmission="automatic",
        equipment=[
            "Панорамная стеклянная крыша с подсветкой Sky Lounge",
            "Автодоводчики дверей",
            "Камеры кругового обзора 360°, передние и задние парктроники",
            "Подогрев передних и задних сидений, обогрев руля и зеркал",
            "Внешний и внутренний спортивный пакет M Sport",
            "Вентиляция передних сидений",
            "Память положения сидений",
            "Адаптивные фары",
            "Проекционный дисплей",
            "Подогрев руля",
            "Электропривод багажника",
            "Ассистент движения по полосе",
            "Дополнительная опция для проверки переноса",
        ],
        extra={"attributes": {"Привод": "4WD"}},
    )
    pdf = render_offer(
        OfferCandidate(listing, VatStatus.UNKNOWN, Decimal(0)),
        Decimal(14150000),
        [image.getvalue(), None, image.getvalue(), second.getvalue()],
    )
    pages = PdfReader(BytesIO(pdf)).pages
    assert len(pages) == 1
    cover = pages[0].extract_text()
    assert "екатеринбург" not in "".join(cover.split()).casefold() and "Город" not in cover
    assert "Комплектация" not in cover and "Не указана" not in cover
    assert "Фото недоступно" not in cover
    assert "Автодоводчики дверей" in cover and "Панорамная стеклянная крыша" in cover
    assert "Ассистент движения по полосе" in " ".join(cover.split())
    assert "Цена с НДС" in " ".join(cover.split())
    assert "Расчётная" not in cover
    assert "ПРЕДВАРИТЕЛЬНАЯ ЦЕНА" not in cover.upper()
    assert "НДС в объявлении не подтверждён" not in " ".join(cover.split())
    assert "НДС требует подтверждения" not in " ".join(cover.split())
    assert "Дополнительная опция для проверки переноса" in " ".join(cover.split())
    assert "Условия" not in cover and "Черновик" not in cover
    assert "Действительно до" not in cover and "1.0.0-rc3" not in cover
    assert rendered_html[0].count("<ul>") == 2
    assert 'class="why"' not in rendered_html[0] and 'class="note"' not in rendered_html[0]
    assert rendered_html[0].count('src="https://proposal.invalid/photo-0.jpg"') == 1
    assert rendered_html[0].count('src="https://proposal.invalid/photo-1.jpg"') == 1
    assert 'src="https://proposal.invalid/photo-2.jpg"' not in rendered_html[0]
    assert 'src="../assets/photo-placeholder.svg"' not in rendered_html[0]


def test_offer_rejects_missing_cover() -> None:
    listing = CarListing(
        source="drom",
        external_id="1",
        brand="BMW",
        model="X5",
        price=100,
        currency="RUB",
        country="RU",
    )
    with pytest.raises(ValueError, match="без основного фото"):
        render_offer(
            OfferCandidate(listing, VatStatus.UNKNOWN, Decimal(0)),
            Decimal(100),
            [None, sample_photo()],
        )


@pytest.mark.parametrize(
    ("brand", "model", "title", "expected"),
    [
        ("aston_martin", "dbx", "", ("Aston Martin", "DBX")),
        ("Aston_Martin", "dbx", "Aston Martin DBX707", ("Aston Martin", "DBX")),
        ("land_rover", "range_rover_sport", "", ("Land Rover", "Range Rover Sport")),
        ("rolls_royce", "ghost", "Новый Rolls-Royce Ghost II", ("Rolls-Royce", "Ghost")),
        ("mazda", "cx_5", "Mazda CX-5, 2024", ("Mazda", "CX-5")),
        ("BMW", "ix", "BMW iX xDrive50", ("BMW", "iX")),
        ("BMW", "ix3", "BMW iX3, 2026", ("BMW", "iX3")),
        ("BMW", "iX", "BMW ix", ("BMW", "iX")),
        ("audi", "e_tron", "Audi e-tron 55", ("Audi", "e-tron")),
        ("Kia", "rio", "Kia Rio, 2020", ("Kia", "Rio")),
        ("Toyota", "land_cruiser_300", "", ("Toyota", "Land Cruiser 300")),
    ],
)
def test_vehicle_name_for_print(
    brand: str,
    model: str,
    title: str,
    expected: tuple[str, str],
) -> None:
    """Сохраняет фирменный регистр и разделители без переноса чужой модификации."""
    listing = CarListing(
        source="auto_ru",
        external_id="1",
        brand=brand,
        model=model,
        title=title,
        price=100,
        currency="RUB",
        country="RU",
    )
    vehicle = display_vehicle(listing)
    assert (vehicle.make, vehicle.model) == expected


def test_auto_ru_group_name_on_cover_and_in_specs() -> None:
    """Печатает название дважды, сохраняя марку, модель и маршрут поиска после рендера."""
    url = "https://auto.ru/cars/new/group/aston_martin/dbx/24083480/24083482/1133747465-96acc877/"
    html = f"""
        <h1 class="CardHead__title">Aston Martin DBX S I, 2026</h1>
        <script type="application/ld+json">
        {{"@type":"Offer","url":"{url}","price":43046600,"priceCurrency":"RUB"}}
        </script>
    """
    (listing,) = parse_auto_ru_html(html, page_url=url)
    assert (listing.brand, listing.model) == ("Aston Martin", "dbx")
    listing.extra["equipment_display"] = "DBX S"
    pdf = render_offer(
        OfferCandidate(listing, VatStatus.INCLUDED, Decimal(0)),
        Decimal(43246600),
        [sample_photo()],
    )
    pages = PdfReader(BytesIO(pdf)).pages
    assert len(pages) == 1
    text = "".join(pages[0].extract_text().split())
    assert text.count("AstonMartinDBX") == 2
    assert "Aston_Martin" not in text and "dbx" not in text
    assert (listing.brand, listing.model) == ("Aston Martin", "dbx")
    filters = CarSearchFilters(brand=listing.brand, model=listing.model)
    assert catalog_search_path(filters, "auto_ru") == "aston_martin/dbx"


def test_model_slug_and_empty_equipment_are_presentable():
    assert [display_model(x) for x in ("cx_5", "rx360", "a8", "iX", "Land Cruiser")] == [
        "CX-5",
        "RX360",
        "A8",
        "iX",
        "Land Cruiser",
    ]
    listing = CarListing(
        source="auto_ru",
        external_id="1",
        brand="mazda",
        model="cx_5",
        price=100,
        currency="RUB",
        country="RU",
    )
    pdf = render_offer(
        OfferCandidate(listing, VatStatus.UNKNOWN, Decimal(0)), Decimal(100), [sample_photo()]
    )
    page = " ".join(PdfReader(BytesIO(pdf)).pages[0].extract_text().split())
    assert "CX-5" in page and "cx_5" not in page
    assert "Оснащение" in page and "требует уточнения" in page


def test_bmw_xm_model_and_trim_are_not_repeated_in_hero() -> None:
    """Показывает модель XM один раз на обложке и привод с заглавной буквы."""
    listing = CarListing(
        source="test",
        external_id="xm",
        brand="BMW",
        model="xm",
        price=100,
        currency="RUB",
        country="RU",
        extra={"equipment_display": "XM 50e", "attributes": {"Привод": "полный"}},
    )
    pdf = render_offer(
        OfferCandidate(listing, VatStatus.UNKNOWN, Decimal(0)),
        Decimal(100),
        [sample_photo()],
    )
    text = " ".join(PdfReader(BytesIO(pdf)).pages[0].extract_text().split())
    assert display_model(listing.model) == "XM"
    assert hero_trim("XM", "XM 50e") == "50e"
    assert hero_trim("XM", "XMax") == "XMax"
    assert "BMW xm" not in text
    assert "Привод Полный" in text
    assert "Комплектация XM 50e" in text
