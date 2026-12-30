from datetime import UTC, datetime, timedelta

import pytest
from app.domain.schemas import CarListing
from app.offers.ports import OfferAdapters
from app.services.offer_workflow import offer_adapters


@pytest.fixture
def fortuner() -> CarListing:
    """Возвращает базовый Fortuner 2026 года без запрошенной комплектации."""
    return CarListing(
        source="auto_ru",
        external_id="base",
        source_url="https://example.com/base",
        brand="Toyota",
        model="Fortuner",
        year=2026,
        price=12_000_000,
        currency="RUB",
        country="RU",
        published_at=datetime.now(UTC) - timedelta(days=5),
        mileage_km=700,
        color="blue",
        equipment=["Обогрев руля"],
        photos=["https://example.com/photo.jpg"],
        extra={"attributes": {"Комплектация": "Base"}},
    )


@pytest.fixture
def adapters() -> OfferAdapters:
    """Изолирует заменяемые зависимости подбора в пределах одного теста."""
    return offer_adapters()
