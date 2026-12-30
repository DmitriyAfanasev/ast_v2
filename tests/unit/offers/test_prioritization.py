from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.cards.prioritization import prioritize_details
from app.services.offer_diagnostics import OfferDiagnostics
from support.offers import FIXED_MARKUP

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


def test_detail_shortlist_uses_cheapest_across_marketplaces() -> None:
    """Выбирает общие 15 самых дешёвых, пропуская известное несоответствие заявке."""
    filters = CarSearchFilters(brand="Zeekr", model="8X", vehicle_condition="used")
    results = {
        source: (
            None,
            [
                CarListing(
                    source=source,
                    external_id=str(index),
                    brand="Zeekr",
                    model="8X",
                    price=Decimal(7_000_000 + index * 100_000 + offset),
                    currency="RUB",
                    country="RU",
                    extra={"vehicle_condition": "new"} if index == 0 else {},
                )
                for index in range(20)
            ],
        )
        for source, offset in (("auto_ru", 0), ("drom", 50_000))
    }
    selected = prioritize_details(results, filters, OfferDiagnostics())
    assert len(selected) == 38
    assert {car.source for _, car in selected} == {"auto_ru", "drom"}
    assert all(car.external_id != "0" for _, car in selected)
    assert [car.price for _, car in selected] == sorted(car.price for _, car in selected)
    assert selected[14][1].price == Decimal(7_800_000)


def test_bmw_x7_ranks_by_offer_price_without_discarding_unknown_vat() -> None:
    """Более дорогой X7 с НДС выгоднее дешёвого без НДС, цену остальных можно уточнить."""
    listings = [
        CarListing(
            source="auto_ru",
            external_id=str(index),
            brand="BMW",
            model="X7",
            price=price,
            description_original=description,
            currency="RUB",
            country="RU",
        )
        for index, (price, description) in enumerate(
            [(14_000_000, ""), (13_350_000, "Цена без НДС"), (15_290_000, "Цена с НДС")],
        )
    ]
    selected = prioritize_details(
        {"auto_ru": (AsyncMock(), listings)},
        CarSearchFilters(brand="BMW", model="X7", budget_rub=17_000_000),
        OfferDiagnostics(),
        vat=Decimal("0.22"),
        markup=FIXED_MARKUP,
    )
    assert [car.price for _, car in selected] == [15_290_000, 13_350_000, 14_000_000]
