from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.search.attempts import offer_search_attempts
from app.offers.selection.ranking import score_listing
from app.providers.base import matches
from app.services.modification_review import ModificationDecision, ModificationReview


@pytest.mark.parametrize(
    ("modification", "badge"),
    [
        ("FSI", "Audi Q3 45 TFSI quattro S tronic"),
        ("45 FSI quattro", "45 TFSI quattro"),
        ("2,0 FSI quattro S tronic", "2.0 TFSI"),
        ("FSI 2.0 quattro S tronic", "2.0 45 TFSI S tronic quattro Fashion"),
    ],
)
async def test_q3_missing_t_requires_confirmed_specs(modification: str, badge: str) -> None:
    """Допускает пропущенную T лишь при совпадении версии, включая точную мощность."""
    filters = CarSearchFilters(
        brand="Audi",
        model="Q3",
        modification=modification,
        year_from=2026,
        nominal_engine_volume_cm3=2000,
        power_hp=Decimal(220),
        drive="full",
        transmission="robot",
    )
    listing = CarListing(
        source="auto_ru",
        external_id="123",
        brand="Audi",
        model="Q3",
        year=2026,
        price=Decimal(5_000_000),
        country="RU",
        currency="RUB",
        engine_volume_cm3=1984,
        power_hp=Decimal(220),
        fuel_type="petrol",
        transmission="робот",
        extra={"attributes": {"Привод": "полный", "Модификация": badge}},
    )
    catalog = AsyncMock()
    decision = ModificationDecision(
        index=0,
        verdict="typo",
        badge=badge,
        catalog_fuels=["petrol"],
        drive_quote="quattro",
        transmission_quote="S tronic",
        source="https://catalog.example.org/45",
    )
    catalog.compare.return_value = [decision]
    review = ModificationReview(filters, catalog)
    assert matches(listing, filters)
    assert score_listing(listing, filters) is None
    assert await review.rejections([listing], filters) == [[]]
    title_only = listing.model_copy(
        update={"title": "Audi Q3 45 TFSI quattro S tronic", "extra": {}, "transmission": None},
    )
    assert matches(title_only, filters, allow_missing=True)
    catalog.compare.return_value = [decision.model_copy(update={"badge": "45 TFSI"})]
    assert await review.rejections([title_only], filters) == [[]]
    wrong_box = title_only.model_copy(update={"transmission": "manual"})
    assert (await review.rejections([wrong_box], filters))[0]
    for changed in (
        {"power_hp": 245},
        {"power_hp": None},
        {"engine_volume_cm3": 2500},
        {"transmission": "automatic"},
        {"fuel_type": "diesel"},
        {"extra": {}, "description_original": "Также предлагаем 45 TFSI quattro S tronic"},
        {"extra": {}, "title": "Audi Q3 45 TFSI"},
        {"extra": {"attributes": {"Модификация": badge, "Привод": "передний"}}},
        {"extra": {"attributes": {"Привод": "полный", "Модификация": "40 TFSI"}}},
        {"extra": {"attributes": {"Привод": "полный", "Модификация": "45 TDI"}}},
    ):
        assert (await review.rejections([listing.model_copy(update=changed)], filters))[0], changed
    catalog.compare.return_value = [decision.model_copy(update={"verdict": "different"})]
    hybrid = title_only.model_copy(update={"title": "Audi Q3 45 TFSI e quattro S tronic"})
    assert (await review.rejections([hybrid], filters))[0]
    for changed in (
        {"power_hp": None},
        {"modification": "45 FSI Sport"},
    ):
        request = filters.model_copy(update=changed)
        assert (await ModificationReview(request, catalog).rejections([listing], request))[0]
    catalog.compare.return_value = [decision]
    for changed in (
        {"modification": "40 FSI"},
        {"search_request": "Нужна Audi Q3 без TFSI"},
        {"search_request": "Только FSI, без турбины"},
    ):
        request = filters.model_copy(update=changed)
        assert (await ModificationReview(request, catalog).rejections([listing], request))[0]
    other = listing.model_copy(update={"model": "Q5"})
    assert (await review.rejections([other], filters))[0]
    previous = listing.model_copy(update={"year": 2025, "mileage_km": 8792})
    _, same_year, low_mileage, expanded = offer_search_attempts(filters)
    assert "year_from" in (await review.rejections([previous], same_year))[0]
    assert "max_mileage_km" in (await review.rejections([previous], low_mileage))[0]
    assert await review.rejections([previous], expanded) == [[]]
    assert "year_from" in (await review.rejections([previous], same_year))[0]
    assert "year_to" in (await review.rejections([listing], expanded))[0]
