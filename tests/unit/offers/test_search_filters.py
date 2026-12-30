from decimal import Decimal

import pytest
from app.domain.schemas import CarSearchFilters
from app.services.provider_filter_rules import provider_filters
from pydantic import ValidationError

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


@pytest.mark.parametrize(
    ("bounds", "field"),
    [
        ({"year_min": 2025, "year_max": 2024}, "year"),
        ({"year_from": 2025, "year_to": 2024}, "year"),
        ({"price_min": 200, "price_max": 100}, "price"),
    ],
)
def test_search_rejects_reversed_ranges(bounds: dict[str, int], field: str) -> None:
    """Запрещает обратные диапазоны, включая прежние имена полей сохранённого запроса."""
    with pytest.raises(ValidationError, match=f"{field}_min must not exceed {field}_max"):
        CarSearchFilters.model_validate(bounds)


def test_provider_search_rules_keep_marketplace_specific_filters() -> None:
    """Не переносит уточнения модели и цены одной площадки в запрос другой."""
    request = CarSearchFilters(
        brand="BMW",
        model="ZX",
        modification="123 Sport",
        year_from=2025,
        year_to=2026,
        price_min=Decimal(100),
        price_max=Decimal(200),
        currency="RUB",
    )
    search = CarSearchFilters(brand="BMW", model="ZX")
    drom = provider_filters("drom", request, search)
    avito = provider_filters("avito", request, search)
    codex = provider_filters("codex", request, search)

    assert (drom.model, drom.price_min, drom.year_from, drom.year_to) == (
        "ZX123",
        None,
        2025,
        2026,
    )
    assert (avito.model, avito.price_min, avito.price_max, avito.currency) == (
        "ZX",
        Decimal(100),
        Decimal(200),
        "RUB",
    )
    assert (codex.model, codex.price_min, codex.year_from) == ("ZX", None, 2025)
    auto_ru = provider_filters("auto_ru", request, search.model_copy(update={"model": "ZX123"}))
    assert auto_ru.model == "ZX"
