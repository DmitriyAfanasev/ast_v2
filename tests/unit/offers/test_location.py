from decimal import Decimal

import pytest
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.cards.analysis import eligible_candidates
from app.offers.cards.prioritization import analysis_batches, prioritize_details
from app.offers.cards.rules import excluded_location
from app.services.offer_diagnostics import OfferDiagnostics
from support.offers import NO_MARKUP

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


@pytest.mark.parametrize(
    ("city", "excluded"),
    [
        ("Чечня", True),
        ("Грозный", True),
        ("ДОНЕЦК", True),
        ("Луганск", True),
        ("г. Владикавказ", True),
        ("Приморский край, г. Владивосток", True),
        ("Находка, Приморский край", False),
        ("Дагестан", True),
        ("Махачкала", True),
        ("Москва", False),
        (None, False),
    ],
)
def test_excluded_locations(city: str | None, excluded: bool) -> None:
    """Исключает заданные места без отбрасывания неизвестного города."""
    listing = CarListing(
        source="drom",
        external_id="1",
        brand="BMW",
        model="X3",
        price=1,
        currency="RUB",
        country="RU",
        city=city,
    )
    assert excluded_location(listing) is excluded


def test_excluded_location_before_loading_and_analysis() -> None:
    """Не расходует лимиты загрузки и анализа на исключённые местоположения."""
    listing = CarListing(
        source="drom",
        external_id="1",
        brand="BMW",
        model="X3",
        price=1,
        currency="RUB",
        country="RU",
        city="Грозный",
    )
    allowed = listing.model_copy(update={"external_id": "2", "city": "Москва"})
    diagnostics = OfferDiagnostics()
    assert prioritize_details(
        {"drom": (None, [listing, allowed])}, CarSearchFilters(), diagnostics
    ) == [
        (None, allowed),
    ]
    batches = analysis_batches([listing, allowed], CarSearchFilters(), Decimal(0), NO_MARKUP)
    assert next(batches)[0] == [allowed]


def test_city_rejections_show_actual_city_or_missing_city() -> None:
    """Показывает в истории город карточки или причину отсутствия подтверждения."""
    listing = CarListing(
        source="drom",
        external_id="1",
        brand="Volkswagen",
        model="Teramont Pro",
        price=6_000_000,
        currency="RUB",
        country="RU",
        city="Мытищи",
    )
    missing_city = listing.model_copy(update={"external_id": "2", "city": None})
    matching = listing.model_copy(update={"external_id": "3", "city": "Санкт-Петербург"})
    diagnostics = OfferDiagnostics()
    candidates = eligible_candidates(
        [listing, missing_city, matching],
        CarSearchFilters(city="Москва или СПб"),
        Decimal("0.22"),
        NO_MARKUP,
        diagnostics,
    )
    assert [candidate.listing.external_id for candidate in candidates] == ["3"]
    assert "в объявлении указан город «Мытищи», в заявке «Москва или СПб»" in diagnostics.summary()
    assert "в объявлении не указан город (в заявке «Москва или СПб»)" in diagnostics.summary()
