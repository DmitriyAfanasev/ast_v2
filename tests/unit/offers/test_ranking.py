from decimal import Decimal

import pytest
from app.domain.markup import Markup
from app.domain.offer_calculation import VatStatus
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.selection.pricing import final_price, select_candidate
from app.offers.selection.ranking import score_listing
from app.offers.selection.vat import listing_vat
from support.offers import NO_MARKUP, candidate


def test_cheapest_among_all_matches_before_preference_score() -> None:
    values = [candidate(i, 1000 + i, 10 - i, VatStatus.INCLUDED) for i in range(5)]
    values.append(candidate(5, 1, 3, VatStatus.INCLUDED))
    values += [candidate(6, 1, 4, VatStatus.INCLUDED), candidate(7, 100_000, 20, VatStatus.UNKNOWN)]
    result = select_candidate(values, vat_rate=Decimal("0.22"), markup=NO_MARKUP)
    assert result is not None and result.listing.external_id == "6"


@pytest.mark.parametrize("premium", [0, 1, 20_000])
def test_default_colors_never_override_price_or_score(premium: int) -> None:
    """Без пожеланий клиента чёрный цвет не даёт преимущества даже при равных ценах."""
    black = candidate(1, 5_000_000 + premium, 0, VatStatus.INCLUDED)
    red = candidate(2, 5_000_000, 1, VatStatus.INCLUDED)
    black.listing.color = "black"
    red.listing.color = "red"
    assert select_candidate([black, red], vat_rate=Decimal(0), markup=Markup()) == red


@pytest.mark.parametrize(
    ("purchase", "total"),
    [(5_000_000, 5_300_000), (10_000_000, 10_300_000), (15_000_000, 15_450_000)],
)
def test_offer_markup(purchase: int, total: int) -> None:
    """Проверяет минимум, точку перехода и процент от закупки по Т-18."""
    item = candidate(1, purchase, 0, VatStatus.INCLUDED)
    assert final_price(item, Decimal("0.22"), Markup()) == total


def test_optional_blue_color_scores_normalized_listing_without_excluding_other_colors():
    filters = CarSearchFilters(brand="Ford", model="F-150", preferences="Желательно синий цвет")
    base = CarListing(
        source="drom",
        external_id="1",
        brand="Ford",
        model="F150",
        price=100,
        currency="RUB",
        country="RU",
        color="синий",
    )
    blue_score = score_listing(base, filters)
    green_score = score_listing(base.model_copy(update={"color": "green"}), filters)
    assert blue_score == 1
    assert green_score == 0


def test_score_and_vat() -> None:
    listing = candidate(1, 2_000_000, 1, VatStatus.UNKNOWN).listing.model_copy(
        update={
            "mileage_km": 9000,
            "color": "black",
            "description_original": "Цена с НДС",
            "year": 2023,
            "engine_volume_cm3": 2000,
            "power_hp": 200,
            "fuel_type": "petrol",
            "transmission": "automatic",
            "photos": ["a", "b", "c", "d"],
            "equipment": ["a", "b", "c"],
        }
    )
    filters = CarSearchFilters(brand="Audi", model="A8", max_mileage_km=10000, color="black")
    assert score_listing(listing, filters) == Decimal(0)
    assert (
        score_listing(
            listing.model_copy(update={"year": 2005}),
            filters.model_copy(update={"year_from": 2022}),
        )
        is None
    )
    assert score_listing(listing.model_copy(update={"engine_volume_cm3": None}), filters) == 0
    assert score_listing(listing.model_copy(update={"photos": ["a"]}), filters) == 0
    assert listing_vat(listing) == VatStatus.INCLUDED
    assert (
        listing_vat(listing.model_copy(update={"description_original": "НДС не указан"}))
        == VatStatus.UNKNOWN
    )
    assert score_listing(listing.model_copy(update={"mileage_km": 10001}), filters) is None
