from uuid import uuid4

import pytest
from app.domain.schemas import CarListing
from app.domain.seller_exclusions import SellerExclusion, SellerMatchType, SellerRules

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Атлас", SellerMatchType.WORD_PREFIX),
        ("  АТЛАС   Краснодар", SellerMatchType.WORD_PREFIX),
        ("Атлас-Сочи", SellerMatchType.WORD_PREFIX),
        ("Атласный", None),
        ("Атлас24", None),
        ("АвтоАтлас", None),
        ("Тест Авто Сочи", None),
        ("  ТЕСТ   Авто ", SellerMatchType.EXACT),
        (None, None),
    ],
)
def test_seller_name_boundaries(name: str | None, expected: SellerMatchType | None) -> None:
    """Расширяет только выбранную запись и не ищет название продавца в заголовке авто."""
    rules = SellerRules.from_entries(
        [
            SellerExclusion(uuid4(), "Атлас", SellerMatchType.WORD_PREFIX),
            SellerExclusion(uuid4(), "Тест Авто"),
        ],
    )
    listing = CarListing(
        source="avito",
        external_id="1",
        brand="Geely",
        model="Atlas",
        title="Атлас Сочи",
        price=4_000_000,
        currency="RUB",
        country="RU",
        extra={"seller_organization": name} if name else {},
    )
    assert rules.match(listing) == expected
