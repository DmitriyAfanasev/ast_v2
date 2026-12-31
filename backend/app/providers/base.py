from typing import Protocol, runtime_checkable

from app.catalog.model_identity import (
    avito_escalade_v,
    catalog_listing_model,
    matches_land_cruiser_300,
)
from app.domain.enums import CalculationMode
from app.domain.errors import InvalidProviderFilters
from app.domain.fuel import matches_fuel
from app.domain.generations import matches_generation
from app.domain.listing_data import is_out_of_stock
from app.domain.location import matches_listing_city
from app.domain.mercedes import is_e_class
from app.domain.model_alternatives import model_alternatives
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import lexus_search_variant, matches_model_name, matches_transmission
from app.offers.search.contracts import Provider as Provider
from app.offers.search.contracts import ProviderAccessRestricted as ProviderAccessRestricted
from app.offers.search.contracts import ProviderFailure as ProviderFailure
from app.offers.search.contracts import ProviderRequestRejected as ProviderRequestRejected
from app.offers.search.contracts import ProviderUnavailable as ProviderUnavailable
from app.pricing.engine import PricingEngine


@runtime_checkable
class SupplementalSearchProvider(Protocol):
    """Описывает поиск новых карточек после исчерпания исходной выдачи."""

    async def search_additional(self, filters: CarSearchFilters) -> list[CarListing]:
        """Возвращает только дополнительные проверенные карточки.

        :param filters: Условия поиска автомобиля.
        :returns: Карточки объявлений в порядке выдачи.
        """
        ...


def matches_stock(listing: CarListing, filters: CarSearchFilters) -> bool:
    """Исключает карточки, которые площадка пометила как недоступные, при поиске в наличии.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :returns: True, если наличие соответствует запросу.
    """
    return not filters.search_in_stock or not is_out_of_stock(listing)


def matches(listing: CarListing, filters: CarSearchFilters, *, allow_missing: bool = False) -> bool:
    """Проверяет карточку по фильтрам и решает, допустимы ли отсутствующие поля.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :param allow_missing: Допускать ли отсутствие данных в краткой карточке.
    :returns: True, если выполнены условия сопоставления.
    """
    if not matches_generation(listing, filters, allow_missing=allow_missing):
        return False
    if not matches_stock(listing, filters) or not matches_fuel(
        listing,
        filters,
        allow_missing=allow_missing,
    ):
        return False
    return (
        _matches_identity(listing, filters, allow_missing)
        and _matches_specs(listing, filters, allow_missing)
        and _matches_ranges(listing, filters, allow_missing)
    )


def _matches_identity(
    listing: CarListing,
    filters: CarSearchFilters,
    allow_missing: bool,
) -> bool:
    """Проверяет марку, модель и цвет по доступным данным выдачи.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :param allow_missing: Допускать ли отсутствие данных в краткой карточке.
    :returns: True, если совпадают идентифицирующие признаки.
    """
    for field, wanted, actual in (
        ("brand", filters.brand, listing.brand),
        ("model", filters.model, listing.model),
        ("color", filters.color, listing.color),
    ):
        if actual is None and allow_missing:
            continue
        if field == "model" and wanted and actual:
            if listing.source == "avito" and avito_escalade_v(filters):
                wanted = "Escalade-V"
            if filters.brand == "Lexus":
                wanted = lexus_search_variant(wanted, filters.modification) or wanted
            if is_e_class(filters.brand, str(wanted)) and is_e_class(listing.brand, str(actual)):
                continue
            series = matches_land_cruiser_300(listing, str(wanted), allow_missing=allow_missing)
            if series is not None:
                if not series:
                    return False
                continue
            if any(
                matches_model_name(
                    listing.brand,
                    model,
                    catalog_listing_model(listing),
                    listing.title,
                )
                for model in model_alternatives(str(wanted))
            ):
                continue
            return False
        if wanted and (actual is None or str(wanted).casefold() != str(actual).casefold()):
            return False
    return True


def _matches_specs(listing: CarListing, filters: CarSearchFilters, allow_missing: bool) -> bool:
    """Сверяет город, трансмиссию и минимальные параметры двигателя.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :param allow_missing: Допускать ли отсутствие данных в краткой карточке.
    :returns: True, если характеристики подходят.
    """
    if filters.city and not (
        (not listing.city and allow_missing) or matches_listing_city(listing, filters.city)
    ):
        return False
    if filters.transmission and not (
        (listing.transmission is None and allow_missing)
        or matches_transmission(filters.transmission, listing.transmission)
    ):
        return False
    if filters.power_hp is not None and (
        (listing.power_hp is None and not allow_missing)
        or (listing.power_hp is not None and listing.power_hp < filters.power_hp)
    ):
        return False
    if filters.engine_volume_cm3 is not None and (
        (listing.engine_volume_cm3 is None and not allow_missing)
        or (
            listing.engine_volume_cm3 is not None
            and listing.engine_volume_cm3 < filters.engine_volume_cm3
        )
    ):
        return False
    return True


def _matches_ranges(listing: CarListing, filters: CarSearchFilters, allow_missing: bool) -> bool:
    """Проверяет рынок, диапазоны и бюджет, требуя валюту для сравнения цен.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :param allow_missing: Допускать ли отсутствие данных в краткой карточке.
    :returns: True, если значения попадают в диапазоны.
    :raises InvalidProviderFilters: Условия поиска не поддерживаются площадкой.
    """
    if filters.countries and listing.country not in filters.countries:
        return False
    if filters.currency and listing.currency != filters.currency:
        return False
    # A price range cannot compare currencies without an explicit conversion.
    if (filters.price_min is not None or filters.price_max is not None) and not filters.currency:
        raise InvalidProviderFilters("currency is required with price filters")
    for value, lower, upper in (
        (listing.year, filters.year_from, filters.year_to),
        (listing.price, filters.price_min, filters.price_max),
        (listing.mileage_km, None, filters.max_mileage_km),
    ):
        if value is None and allow_missing:
            continue
        if lower is not None and (value is None or value < lower):
            return False
        if upper is not None and (value is None or value > upper):
            return False
    if filters.budget_rub is not None:
        if (
            PricingEngine().calculate(listing, CalculationMode.ESTIMATE).total_rub
            > filters.budget_rub
        ):
            return False
    return True


def remember_listing_urls(urls: dict[str, str], listings: list[CarListing]) -> None:
    """Сохраняет последние 200 ссылок для загрузки карточки по идентификатору.

    :param urls: Адреса ресурсов в порядке обхода.
    :param listings: Карточки объявлений для обработки.
    """
    for listing in listings:
        if listing.source_url:
            urls[listing.external_id] = listing.source_url
    while len(urls) > 200:
        urls.pop(next(iter(urls)))


def remember_search_page(pages: dict[str, str] | None, url: str, html: str) -> None:
    """Ограничивает объём кэша выдачи заявки шестью миллионами символов.

    :param pages: Страницы выдачи.
    :param url: Адрес ресурса.
    :param html: Исходная разметка страницы.
    """
    if pages is None or len(html) > 6_000_000:
        return
    if url in pages and pages[url] == html:
        return
    pages.pop(url, None)
    while pages and sum(map(len, pages.values())) + len(html) > 6_000_000:
        pages.pop(next(iter(pages)))
    pages[url] = html
