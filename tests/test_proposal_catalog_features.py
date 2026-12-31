from datetime import datetime
from decimal import Decimal
from io import BytesIO

import pytest
from app.core.config import Settings
from app.documents.offer import proposal_features, render_offer
from app.domain.equipment import clean_equipment
from app.domain.markup import Markup
from app.domain.offer_calculation import VatStatus
from app.domain.quote_contacts import QuoteContacts
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.models import OfferCandidate
from app.quotes.models import QuoteBranding
from app.services.offer_workflow import prepare_offer
from PIL import Image
from pypdf import PdfReader

NO_MARKUP = Markup(Decimal(0), Decimal(0))


def listing(**updates):
    base = CarListing(
        source="test",
        external_id="1",
        brand="Audi",
        model="SQ8",
        price=100,
        currency="RUB",
        country="RU",
        extra={
            "attributes": {"Привод": "полный"},
            "catalog_specs": {
                "Размер колёс": "285/45 R21",
                "Количество мест": "5",
                "Тип задней подвески": "Независимая, пневмоэлемент",
                "Тип передней подвески": "Независимая, пружинная",
                "Объём топливного бака": "85 л",
            },
        },
    )
    return base.model_copy(update=updates)


def test_highlights_use_seller_options_and_prioritize_cabin_features():
    car = listing(
        equipment=[
            "Подогрев сидений",
            "Легкосплавные диски",
            "Многофункциональный руль",
            "Мультимедийный экран",
            "Цифровая приборная панель",
            "Панорамная крыша",
        ]
    )
    features = proposal_features(car)
    assert features[:3] == [
        "Цифровая приборная панель",
        "Мультимедийный экран",
        "Многофункциональный руль",
    ]
    assert all("(каталог)" not in item for item in features)


def test_catalog_technical_specs_are_not_presented_as_equipment():
    car = listing(
        equipment=[
            "Легкосплавные диски R21",
            "Передняя подвеска: независимая",
            "Топливный бак 85 л",
        ]
    )
    assert proposal_features(car) == ["Легкосплавные диски R21"]
    assert proposal_features(listing()) == []
    assert proposal_features(listing(extra={"attributes": {"Привод": "полный"}})) == []


def test_generated_offer_shows_seller_features_on_one_page() -> None:
    """Проверяет, что характеристики каталога не создают отдельную страницу."""
    image = BytesIO()
    Image.new("RGB", (40, 40), "gray").save(image, "JPEG")
    car = listing(
        equipment=[
            "цифровая приборная панель",
            "мультимедийный экран BMW xDrive 3D",
            "Многофункциональный руль",
        ]
    )
    pdf = render_offer(
        OfferCandidate(car, VatStatus.UNKNOWN, Decimal(0)), Decimal(100), [image.getvalue()]
    )
    pages = PdfReader(BytesIO(pdf)).pages
    assert len(pages) == 1
    cover = " ".join(pages[0].extract_text().split())
    assert "Цифровая приборная панель" in cover
    assert "Мультимедийный экран BMW xDrive 3D" in cover
    assert "цифровая приборная панель" not in cover
    assert "(каталог)" not in cover
    assert "Характеристики модификации" not in cover


def test_option_count_is_not_shown_as_trim():
    image = BytesIO()
    Image.new("RGB", (40, 40), "gray").save(image, "JPEG")
    car = listing(equipment=["Подогрев сидений"], extra={"equipment_display": "13 опций"})
    pdf = render_offer(
        OfferCandidate(car, VatStatus.UNKNOWN, Decimal(0)), Decimal(100), [image.getvalue()]
    )
    cover = PdfReader(BytesIO(pdf)).pages[0].extract_text()
    assert "13 опций" not in cover
    assert "Подогрев сидений" in cover


def test_catalog_equipment_has_no_label_or_duplicate_appendix():
    """Показывает ключевое оснащение из каталога на одной странице."""
    image = BytesIO()
    Image.new("RGB", (40, 40), "gray").save(image, "JPEG")
    car = listing(extra={"catalog_equipment": ["Подогрев сидений", "Климат-контроль"]})
    pdf = render_offer(
        OfferCandidate(car, VatStatus.UNKNOWN, Decimal(0)), Decimal(100), [image.getvalue()]
    )
    pages = PdfReader(BytesIO(pdf)).pages
    assert "по каталогу" not in pages[0].extract_text()
    assert len(pages) == 1
    assert "Подогрев сидений" in pages[0].extract_text()


def test_long_equipment_list_prints_only_key_options() -> None:
    """Печатает шестнадцать позиций с приоритетными опциями и полной галереей."""
    photos = []
    for shade in range(40, 160, 20):
        image = BytesIO()
        Image.new("RGB", (40, 40), (shade, shade, shade)).save(image, "JPEG")
        photos.append(image.getvalue())
    seller = [
        f"Опция продавца {i:02} — дополнительные настройки комфорта для пассажиров второго ряда"
        for i in range(15)
    ] + ["Камера кругового обзора"]
    catalog = [seller[0], "Адаптивный круиз-контроль"]
    car = listing(equipment=seller, extra={"catalog_equipment": catalog})
    pages = PdfReader(
        BytesIO(
            render_offer(
                OfferCandidate(car, VatStatus.UNKNOWN, Decimal(0)),
                Decimal(100),
                photos,
            )
        )
    ).pages
    assert len(pages) == 1
    cover = " ".join(pages[0].extract_text().split())
    assert "Камера кругового обзора" in cover and "Адаптивный круиз-контроль" in cover
    for i in range(14):
        assert f"Опция продавца {i:02}" in cover
    assert cover.count("Опция продавца 00") == 1
    assert "Опция продавца 14" not in cover


@pytest.mark.asyncio
@pytest.mark.usefixtures("offline_engine_catalog")
async def test_offer_is_not_created_without_actual_equipment(monkeypatch):
    car = CarListing(
        source="auto_ru",
        external_id="1",
        brand="Mazda",
        model="CX-5",
        price=100,
        currency="RUB",
        country="RU",
        year=datetime.now().year,
        mileage_km=16,
        extra={"equipment_display": "13 опций"},
    )

    class Provider:
        async def search(self, filters):
            return [car]

        async def get_listing(self, listing_id):
            return car

    async def extract(text, client):
        return CarSearchFilters(brand="Mazda", model="CX-5")

    monkeypatch.setattr("app.services.offer_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.offer_workflow.get_provider", lambda name: Provider())
    with pytest.raises(RuntimeError, match="Не удалось получить оснащение"):
        await prepare_offer("text", Settings(enabled_providers="auto_ru"), Decimal(0), NO_MARKUP)


def test_manual_equipment_is_not_duplicated_across_pdf_pages():
    """Проверяет PDF после резервной очистки кодов и повторов из заявки."""
    image = BytesIO()
    Image.new("RGB", (40, 40), "gray").save(image, "JPEG")
    options = clean_equipment(
        [
            "3FU Панорамная крыша",
            "Панорамная крыша",
            "4A4 Подогрев сидений",
            "Подогрев сидений (передних и задних)",
            *[f"Опция {i:02}" for i in range(15)],
        ]
    )
    pdf = render_offer(
        OfferCandidate(listing(equipment=options), VatStatus.UNKNOWN, Decimal(0)),
        Decimal(100),
        [image.getvalue()],
    )
    text = " ".join(" ".join(page.extract_text().split()) for page in PdfReader(BytesIO(pdf)).pages)
    assert text.count("Панорамная крыша") == 1
    assert text.count("Подогрев сидений") == 1
    assert "3FU" not in text and "4A4" not in text
    assert "передних и задних" in text


def test_drive_is_only_in_vehicle_details_not_equipment():
    """Исключает тип привода из оснащения, сохраняя электропривод крышки багажника."""
    image = BytesIO()
    Image.new("RGB", (40, 40), "gray").save(image, "JPEG")
    car = listing(
        equipment=[
            "Полный привод",
            "Электропривод крышки багажника",
            *[f"Опция {i}" for i in range(15)],
            "4WD",
        ],
        extra={"attributes": {"Привод": "полный"}, "catalog_equipment": ["Привод: полный"]},
    )
    assert "Полный привод" not in proposal_features(car)
    pages = PdfReader(
        BytesIO(
            render_offer(
                OfferCandidate(car, VatStatus.UNKNOWN, Decimal(0)),
                Decimal(100),
                [image.getvalue()],
            )
        )
    ).pages
    cover = " ".join(pages[0].extract_text().split())
    text = " ".join(" ".join(page.extract_text().split()) for page in pages)
    assert "Привод Полный" in cover
    assert "Полный привод" not in text and "4WD" not in text and "Привод: полный" not in text
    assert "Электропривод крышки багажника" in text


@pytest.mark.parametrize("branding", [QuoteBranding.AST, QuoteBranding.ANONYMOUS])
def test_offer_branding_in_pdf(branding: QuoteBranding) -> None:
    """Проверяет наличие реквизитов АСТ только в фирменном PDF."""
    image = BytesIO()
    Image.new("RGB", (40, 40), "gray").save(image, "JPEG")
    pdf = render_offer(
        OfferCandidate(listing(), VatStatus.UNKNOWN, Decimal(0)),
        Decimal(100),
        [image.getvalue()],
        branding=branding,
    )
    reader = PdfReader(BytesIO(pdf))
    assert len(reader.pages) == 1
    page = reader.pages[0]
    text = " ".join(page.extract_text().split())
    assert "Предварительное ·" in text
    assert "№" not in text
    assert ("АСТ" in text) == (branding == QuoteBranding.AST)
    links = {link.get_object()["/A"]["/URI"] for link in page.get("/Annots", [])}
    if branding == QuoteBranding.AST:
        assert text.count("avtonds.ru") == 2
        assert "zakaz@avtonds.ru" in text
        assert links == {"mailto:zakaz@avtonds.ru"}
    else:
        assert "avtonds" not in text
        assert links == set()
    assert ("АСТ" in str(reader.metadata)) == (branding == QuoteBranding.AST)
    assert "Контакт" not in text


@pytest.mark.parametrize("branding", [QuoteBranding.AST, QuoteBranding.ANONYMOUS])
@pytest.mark.parametrize(
    ("name", "phone", "email", "signature"),
    [
        (
            "Дмитрий",
            "89000000000",
            "manager+kp@example.com",
            "Дмитрий · +7 900 000-00-00 · manager+kp@example.com",
        ),
        ("Дмитрий", "+7 (900) 000-00-00", None, "Дмитрий · +7 900 000-00-00"),
        (None, "+7 (900) 000-00-00", None, "+7 900 000-00-00"),
        (None, None, "manager+kp@example.com", "manager+kp@example.com"),
        ("Анна & Иван", None, None, "Анна & Иван"),
    ],
)
def test_offer_has_clickable_contacts_below_equipment(
    branding: QuoteBranding,
    name: str | None,
    phone: str | None,
    email: str | None,
    signature: str,
) -> None:
    """Проверяет контакты и ссылки на одной странице с галереей и оснащением."""
    images = []
    for shade in range(6):
        image = BytesIO()
        Image.new("RGB", (80, 60), (60 + shade * 20, 70, 90)).save(image, "JPEG")
        images.append(image.getvalue())
    options = [
        f"Опция {index:02} — регулировка и сохранение индивидуальных настроек"
        for index in range(1, 17)
    ]
    car = listing(equipment=options)
    contacts = QuoteContacts(manager_name=name, manager_phone=phone, manager_email=email)
    pdf = render_offer(
        OfferCandidate(car, VatStatus.UNKNOWN, Decimal(0)),
        Decimal(100),
        images,
        branding=branding,
        contacts=contacts,
    )
    pages = PdfReader(BytesIO(pdf)).pages
    assert len(pages) == 1
    page = pages[0]
    text = " ".join(page.extract_text().split())
    assert "Опция 16" in text
    assert signature in text
    for label in ("Контакт", "Телефон менеджера", "Почта менеджера", "Почта компании"):
        assert label not in text
    assert ("АСТ · Автомобили с НДС" in text) == (branding == QuoteBranding.AST)
    assert ("avtonds" in text) == (branding == QuoteBranding.AST)
    links = [annot.get_object() for annot in page.get("/Annots", []) if "/A" in annot.get_object()]
    expected_links = set()
    if branding == QuoteBranding.AST:
        expected_links.add("mailto:zakaz@avtonds.ru")
    if phone:
        expected_links.add("tel:+79000000000")
    if email:
        expected_links.add("mailto:manager%2Bkp@example.com")
    assert {link["/A"]["/URI"] for link in links} == expected_links
    for link in links:
        bottom, top = sorted((link["/Rect"][1], link["/Rect"][3]))
        assert 0 < bottom < top < 72
