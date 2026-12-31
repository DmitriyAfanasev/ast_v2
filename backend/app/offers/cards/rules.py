"""Проверки объявления перед загрузкой и анализом."""

import re

from app.domain.errors import InvalidListing
from app.domain.location import is_excluded_location
from app.domain.publication import RECENT_DAYS, is_recent_publication
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_exclusions import SellerMatchType, SellerRules
from app.offers.models import OfferCandidate
from app.offers.selection.eligibility import listing_rejections
from app.offers.selection.ranking import preference_score
from app.offers.selection.vat import listing_vat
from app.quotes.links import resolve_link

OUT_OF_STOCK_REASON = "Автомобиль снят с продажи или недоступен из наличия."
MAX_DETAIL_CANDIDATES = 15


def seller_exclusion_reason(listing: CarListing, rules: SellerRules) -> str | None:
    """Поясняет срабатывание правила без публикации имени продавца.

    :param listing: Карточка объявления.
    :param rules: Правила исключения продавцов.
    :returns: Причина исключения продавца, если есть, иначе None.
    """
    match_type = rules.match(listing)
    if match_type == SellerMatchType.WORD_PREFIX:
        return "Организация продавца исключена из подбора. Совпало начало названия."
    if match_type == SellerMatchType.EXACT:
        return "Организация продавца исключена из подбора."
    return None


def excluded_location(listing: CarListing) -> bool:
    """Проверяет местоположение объявления по общему списку исключений.

    :param listing: Карточка объявления.
    :returns: True, если место исключено.
    """
    return is_excluded_location(listing.city)


def outside_production_year(listing: CarListing, filters: CarSearchFilters) -> bool:
    """Отсекает известный год вне диапазона, оставляя неполные карточки для уточнения.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :returns: True, если год выпуска вне запроса.
    """
    return listing.year is not None and (
        (filters.year_from is not None and listing.year < filters.year_from)
        or (filters.year_to is not None and listing.year > filters.year_to)
    )


def listing_key(url: str | None) -> tuple[str, str] | None:
    """Сверяет объявления по площадке и публичному ID, включая выдачу Автоники.

    :param url: Адрес ресурса.
    :returns: Площадка и идентификатор объявления, если есть, иначе None.
    """
    if not url:
        return None
    try:
        platform, canonical = resolve_link(re.sub(r"^http://", "https://", url, flags=re.I))
    except InvalidListing:
        return None
    slug = canonical.rstrip("/").rsplit("/", 1)[-1]
    return platform, slug.rsplit("_", 1)[-1] if platform == "avito" else slug


def rejection_reasons(listing: CarListing, filters: CarSearchFilters) -> list[str]:
    """Сохраняет порядок причин, не дублируя совпавшие ограничения поколения.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :returns: Причины отклонения.
    """
    return list(dict.fromkeys(listing_rejections(listing, filters)))


def verified_candidate(listing: CarListing, filters: CarSearchFilters) -> OfferCandidate:
    """Рассчитывает признаки прошедшей фильтры машины только по проверенной версии.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :returns: Проверенный кандидат для КП.
    """
    if filters.vehicle_condition == "new" and listing.mileage_km is not None:
        listing = listing.model_copy(
            update={"extra": {**listing.extra, "considered_new_by_mileage": True}},
        )
    elif "considered_new_by_mileage" in listing.extra:
        extra = dict(listing.extra)
        extra.pop("considered_new_by_mileage")
        listing = listing.model_copy(update={"extra": extra})
    return OfferCandidate(listing, listing_vat(listing), preference_score(listing, filters))


def outside_publication_period(listing: CarListing, filters: CarSearchFilters) -> bool:
    """Проверяет известную дату публикации по периоду текущей попытки.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :returns: True, если дата публикации вне периода.
    """
    return listing.published_at is not None and not is_recent_publication(
        listing.published_at,
        filters.search_recent_days or RECENT_DAYS,
    )
