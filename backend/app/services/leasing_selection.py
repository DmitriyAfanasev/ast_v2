"""Conservative selection rules for automated leasing offers."""

import re
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from app.domain.schemas import CarListing, CarSearchFilters


class VatStatus(StrEnum):
    INCLUDED = "included"
    EXCLUDED = "excluded"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class LeasingCandidate:
    listing: CarListing
    vat: VatStatus
    score: Decimal


def apply_mileage_default(filters: CarSearchFilters) -> CarSearchFilters:
    if filters.max_mileage_km is not None:
        return filters
    return filters.model_copy(update={"max_mileage_km": 10_000})


def listing_vat(listing: CarListing) -> VatStatus:
    """Only explicit statements in source text establish an included VAT price."""
    text = f"{listing.title} {listing.description_original}".casefold()
    excluded = bool(re.search(r"\bбез\s+ндс\b", text))
    included = bool(re.search(r"\bс\s+ндс\b|\bндс\s+включ[её]н", text))
    attributes = listing.extra.get("attributes")
    if isinstance(attributes, dict):
        labels = " ".join(str(key) for key in attributes).casefold()
        excluded |= bool(re.search(r"\bбез\s+ндс\b", labels))
        included |= bool(re.search(r"\bпродажа\s+с\s+ндс\b", labels))
    if included and not excluded:
        return VatStatus.INCLUDED
    if excluded and not included:
        return VatStatus.EXCLUDED
    return VatStatus.UNKNOWN


def _bmw_x3_long_30l(listing: CarListing, requested: str) -> bool:
    """Recognize the two public names for this BMW X3 variant, with generation evidence."""
    if listing.brand.casefold() != "bmw" or listing.model.casefold() != "x3":
        return False
    if not re.fullmatch(r"\s*long\s+30l\s+xdrive\s+iv\s*", requested, re.IGNORECASE):
        return False
    equipment = str(listing.extra.get("equipment_display") or "")
    if not re.search(r"(?<!\w)xdrive\s*30li(?!\w)", equipment, re.IGNORECASE):
        return False
    attributes = listing.extra.get("attributes")
    if not isinstance(attributes, dict):
        return False
    return bool(re.search(
        r"(?<!\d)4\s+поколение\b", str(attributes.get("Поколение", "")), re.IGNORECASE
    ))


def score_listing(listing: CarListing, filters: CarSearchFilters) -> Decimal | None:
    """Require usable facts and mandatory request constraints before scoring wishes."""
    if listing.demonstration or listing.currency != "RUB" or listing.price <= 0:
        return None
    for field in ("brand", "model"):
        wanted = getattr(filters, field)
        if wanted and getattr(listing, field).casefold() != wanted.casefold():
            return None
    if filters.modification:
        badge = re.escape(filters.modification.casefold())
        text = (f"{listing.title} {listing.model} {listing.description_original} "
                f"{listing.extra.get('equipment_display', '')}").casefold()
        structured = (f"{listing.title} {listing.model} "
                      f"{listing.extra.get('equipment_display', '')}").casefold()
        parts = filters.modification.casefold().split()
        split_match = len(parts) > 1 and all(
            re.search(r"(?<!\w)" + re.escape(part) + r"(?!\w)", structured)
            for part in parts
        )
        if not re.search(r"(?<!\w)" + badge + r"(?!\w)", text) and not split_match and not _bmw_x3_long_30l(
            listing, filters.modification
        ):
            return None
    if filters.city and (not listing.city or listing.city.casefold() != filters.city.casefold()):
        return None
    if filters.year_from is not None and (listing.year is None or listing.year < filters.year_from):
        return None
    if filters.year_to is not None and (listing.year is None or listing.year > filters.year_to):
        return None
    if filters.engine_volume_cm3 is not None:
        volume = listing.engine_volume_cm3
        if volume is None:
            display = str(listing.extra.get("engine_volume_display", ""))
            match = re.fullmatch(r"(\d+[.,]\d+)\s*л", display)
            if match:
                volume = int(Decimal(match[1].replace(",", ".")) * 1000)
        if volume is None or abs(volume - filters.engine_volume_cm3) > 100:
            return None
    for field in ("fuel_type", "transmission", "color", "power_hp"):
        wanted = getattr(filters, field)
        if wanted and str(getattr(listing, field)).casefold() != str(wanted).casefold():
            return None
    if filters.max_mileage_km is not None and (
        listing.mileage_km is None or listing.mileage_km > filters.max_mileage_km
    ):
        return None
    score = Decimal(0)
    haystack = " ".join(
        [
            listing.description_original,
            listing.description_ru or "",
            *listing.equipment,
            listing.color or "",
        ]
    ).casefold()
    for word in re.findall(r"[\w-]{3,}", filters.preferences.casefold()):
        if word in haystack:
            score += 1
    if listing.year is not None and (filters.year_from is not None or filters.year_to is not None):
        if (filters.year_from is None or listing.year >= filters.year_from) and (
            filters.year_to is None or listing.year <= filters.year_to
        ):
            score += 1
    return score


def final_price(candidate: LeasingCandidate, vat_rate: Decimal, markup: Decimal) -> Decimal:
    if vat_rate < 0 or markup < 0 or not vat_rate.is_finite() or not markup.is_finite():
        raise ValueError("VAT rate and markup must be finite and non-negative")
    price = candidate.listing.price
    if candidate.vat != VatStatus.INCLUDED:
        price *= 1 + vat_rate
    return (price + markup).quantize(Decimal("0.01"))


def select_candidate(
    candidates: list[LeasingCandidate],
    *,
    vat_rate: Decimal,
    markup: Decimal,
) -> LeasingCandidate | None:
    eligible = [
        item for item in candidates if item.listing.currency == "RUB" and item.score.is_finite()
    ]
    top = sorted(
        eligible, key=lambda item: (-item.score, item.listing.source, item.listing.external_id)
    )[:5]
    return min(
        top,
        key=lambda item: (
            final_price(item, vat_rate, markup),
            -item.score,
            item.listing.source,
            item.listing.external_id,
        ),
        default=None,
    )
