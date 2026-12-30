from collections import Counter
from decimal import Decimal

import pytest
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.cards.prioritization import analysis_batches
from support.offers import NO_MARKUP

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


def test_complete_match_after_first_thirty_is_prioritized_without_dropping_unknowns() -> None:
    """Полное совпадение идёт первым, а неполные карточки остаются для проверки."""
    filters = CarSearchFilters(brand="Ford", model="Ranger", color="black", power_hp=250)
    base = dict(
        source="auto_ru", brand="Ford", model="Ranger", price=1, currency="RUB", country="RU"
    )
    listings = [
        CarListing(external_id=str(i), color="orange", power_hp=243, **base) for i in range(31)
    ]
    listings.append(CarListing(external_id="partial", color=None, power_hp=250, **base))
    listings.append(CarListing(external_id="match", color="black", power_hp=250, **base))
    batches = analysis_batches(listings, filters, Decimal(0), NO_MARKUP)
    ranked = [listing for batch, _ in batches for listing in batch]
    assert ranked[0].external_id == "match"
    assert Counter(item.external_id for item in ranked) == Counter(
        item.external_id for item in listings
    )


def test_cheaper_incomplete_summary_is_checked_for_requested_trim() -> None:
    """Дешёвая карточка без описания версии остаётся в начале очереди на проверку."""
    filters = CarSearchFilters(
        brand="Lexus", model="RX300", modification="Black Edition", color="black",
    )
    base = dict(
        source="drom", brand="Lexus", model="RX300", currency="RUB", country="RU", color="black",
    )
    listings = [
        CarListing(external_id="cheap", price=100, **base),
        CarListing(
            external_id="trim",
            price=200,
            extra={"equipment_display": "2.0 AT Black Edition"},
            **base,
        ),
    ]
    first_batch, _ = next(analysis_batches(listings, filters, Decimal(0), NO_MARKUP))
    assert first_batch[0].external_id == "cheap"
