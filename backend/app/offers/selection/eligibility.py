"""Проверка обязательных условий подбора."""

import re
from collections.abc import Iterator

from app.domain.generations import resolve_generation
from app.domain.location import matches_listing_city
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import (
    COLORS,
    normalize_taxonomy,
)
from app.domain.vehicle_request import matches_model_year
from app.offers.selection.model_matching import model_rejections
from app.offers.selection.specifications import specification_rejections


def matches_required_evidence(listing: CarListing, filters: CarSearchFilters) -> str | None:
    """Проверяет ограничения по цвету салона по данным объявления до проверки фотографий.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :returns: Причина отклонения или None, если противоречий нет.
    """
    if filters.excluded_interior_colors:
        attributes = listing.extra.get("attributes")
        stated_colors = re.findall(
            r"^[^\w\n]*(?:(?:цвет[ \t]+салона|салон)[ \t]*:|"
            r"(?:двухцветный|комбинированный)[ \t]+(?:кожаный[ \t]+)?салон\b)"
            r"[ \t]*([^\n.!?;]+)",
            listing.description_original,
            flags=re.IGNORECASE | re.MULTILINE,
        )
        if isinstance(attributes, dict):
            stated_colors.extend(
                color
                for key in ("Цвет салона", "Цвет обивки", "Цвет интерьера")
                if isinstance(color := attributes.get(key), str)
            )
        actual = " ".join(stated_colors).casefold().replace("ё", "е")
        known = {
            name
            for name, variants in COLORS.items()
            if any(
                re.search(r"(?<!\w)" + re.escape(variant.replace("ё", "е")) + r"\w*", actual)
                for variant in variants
            )
        }
        excluded = {
            normalize_taxonomy("color", value) for value in filters.excluded_interior_colors
        }
        if not known:
            return "interior_color_unconfirmed"
        if known & excluded:
            return "interior_color_excluded"
    return None


def listing_rejections(listing: CarListing, filters: CarSearchFilters) -> Iterator[str]:
    """Выдаёт нарушенные критерии, позволяя остановиться при первом отказе.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :yields: Причины отклонения объявления.
    """
    if listing.demonstration or listing.currency != "RUB" or listing.price <= 0:
        if listing.demonstration:
            yield "demonstration=True"
        if listing.currency != "RUB":
            yield f"currency={listing.currency!r} (expected RUB)"
        if listing.price <= 0:
            yield f"price={listing.price} (must be positive)"
        return
    filters = resolve_generation(filters)
    yield from model_rejections(listing, filters)
    if filters.city and not matches_listing_city(listing, filters.city):
        yield "city"
    if filters.year_from is not None and (listing.year is None or listing.year < filters.year_from):
        yield "year_from"
    if filters.year_to is not None and (listing.year is None or listing.year > filters.year_to):
        yield "year_to"
    if not matches_model_year(listing, filters):
        yield "model_year"
    yield from specification_rejections(listing, filters)
