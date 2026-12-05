import re
from typing import Protocol

from app.domain.enums import CalculationMode
from app.domain.errors import InvalidProviderFilters
from app.domain.schemas import CarListing, CarSearchFilters
from app.pricing.engine import PricingEngine


class ProviderUnavailable(RuntimeError):
    """Access is unavailable; never interpret this as an empty successful search."""


class ProviderRequestRejected(ProviderUnavailable):
    """The same request cannot succeed unchanged; do not automatically retry it."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class ProviderAccessRestricted(ProviderUnavailable):
    """A source challenge must stop automatic retries until access is restored."""


class Provider(Protocol):
    name: str

    async def search(self, filters: CarSearchFilters) -> list[CarListing]: ...

    async def get_listing(self, listing_id: str) -> CarListing: ...


def matches(listing: CarListing, filters: CarSearchFilters, *, allow_missing: bool = False) -> bool:
    for field in (
        "make",
        "model",
        "fuel",
        "transmission",
        "color",
        "engine_volume_cm3",
        "power_hp",
    ):
        wanted = getattr(filters, field)
        actual = getattr(listing, field)
        if actual is None and allow_missing:
            continue
        if field == "model" and wanted and actual:
            if re.sub(r"[\s_-]+", "", str(wanted).casefold()) == re.sub(
                r"[\s_-]+", "", str(actual).casefold()
            ):
                continue
        if wanted and (actual is None or str(wanted).casefold() != str(actual).casefold()):
            return False
    if filters.countries and listing.country not in filters.countries:
        return False
    if filters.currency and listing.currency != filters.currency:
        return False
    # A price range cannot compare currencies without an explicit conversion.
    if (filters.price_min is not None or filters.price_max is not None) and not filters.currency:
        raise InvalidProviderFilters("currency is required with price filters")
    for actual, lower, upper in (
        (listing.year, filters.year_min, filters.year_max),
        (listing.price, filters.price_min, filters.price_max),
        (listing.mileage_km, None, filters.mileage_max),
    ):
        if actual is None and allow_missing:
            continue
        if lower is not None and (actual is None or actual < lower):
            return False
        if upper is not None and (actual is None or actual > upper):
            return False
    if filters.budget_rub is not None:
        if (
            PricingEngine().calculate(listing, CalculationMode.ESTIMATE).total_rub
            > filters.budget_rub
        ):
            return False
    return True


ListingProvider = Provider
