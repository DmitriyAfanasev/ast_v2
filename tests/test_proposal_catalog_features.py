from decimal import Decimal
from io import BytesIO

from app.domain.schemas import CarListing
from app.services.leasing_selection import LeasingCandidate, VatStatus
from app.services.leasing_workflow import proposal_features, render_offer
from PIL import Image
from pypdf import PdfReader


def listing(**updates):
    base = CarListing(source="test", external_id="1", brand="Audi", model="SQ8", price=100,
                      currency="RUB", country="RU", extra={"attributes": {"Привод": "полный"},
                      "catalog_specs": {"Размер колёс": "285/45 R21", "Количество мест": "5",
                                        "Тип задней подвески": "Независимая, пневмоэлемент",
                                        "Тип передней подвески": "Независимая, пружинная",
                                        "Объём топливного бака": "85 л"}})
    return base.model_copy(update=updates)


def test_highlights_use_seller_options_and_prioritize_cabin_features():
    car = listing(equipment=["Подогрев сидений", "Легкосплавные диски", "Многофункциональный руль",
                             "Мультимедийный экран", "Цифровая приборная панель", "Панорамная крыша"])
    features = proposal_features(car)
    assert features[:4] == ["Полный привод", "Цифровая приборная панель",
                            "Мультимедийный экран", "Многофункциональный руль"]
    assert len(features) <= 12
    assert all("(каталог)" not in item for item in features)


def test_catalog_technical_specs_are_not_presented_as_equipment():
    car = listing(equipment=["Легкосплавные диски R21", "Передняя подвеска: независимая",
                             "Топливный бак 85 л"])
    assert proposal_features(car) == ["Полный привод", "Легкосплавные диски R21"]
    assert proposal_features(listing()) == ["Полный привод"]
    assert proposal_features(listing(extra={"attributes": {"Привод": "полный"}})) == ["Полный привод"]


def test_generated_offer_shows_seller_features_and_catalog_appendix():
    image = BytesIO()
    Image.new("RGB", (40, 40), "gray").save(image, "JPEG")
    car = listing(equipment=["Цифровая приборная панель", "Мультимедийный экран", "Многофункциональный руль"])
    pdf = render_offer(LeasingCandidate(car, VatStatus.UNKNOWN, Decimal(0)), Decimal(100),
                       [image.getvalue()])
    pages = PdfReader(BytesIO(pdf)).pages
    cover = pages[0].extract_text()
    assert "Цифровая приборная панель" in cover
    assert "Мультимедийный экран" in cover
    assert "(каталог)" not in cover
    assert "Характеристики модификации" in pages[1].extract_text()
