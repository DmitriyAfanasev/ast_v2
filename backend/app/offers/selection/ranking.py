"""Баллы за совпадение с пожеланиями заявки."""

import re
from decimal import Decimal

from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import COLORS
from app.offers.selection.eligibility import listing_rejections


def score_listing(listing: CarListing, filters: CarSearchFilters) -> Decimal | None:
    """Возвращает баллы пожеланий только для подходящих автомобилей.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :returns: Оценка объявления, если есть, иначе None.
    """
    if next(listing_rejections(listing, filters), None) is not None:
        return None
    return preference_score(listing, filters)


def preference_score(listing: CarListing, filters: CarSearchFilters) -> Decimal:
    """Считает баллы пожеланий после проверки обязательных условий.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :returns: Оценка соответствия предпочтениям.
    """
    if not filters.preferences:
        return Decimal(0)
    score = Decimal(0)
    haystack = " ".join(
        [
            listing.description_original,
            listing.description_ru or "",
            *listing.equipment,
            listing.color or "",
        ]
    ).casefold()
    words = re.findall(r"[\w-]{3,}", filters.preferences.casefold())
    color_tokens = {variant.casefold() for variants in COLORS.values() for variant in variants}
    requested_colors = {
        color
        for color, variants in COLORS.items()
        if any(variant.casefold() in words for variant in variants)
    }
    if listing.color and listing.color.casefold() in requested_colors:
        score += 1
    for word in words:
        if (
            word not in color_tokens
            and word not in {"желательно", "предпочтительно", "цвет"}
            and word in haystack
        ):
            score += 1
    return score
