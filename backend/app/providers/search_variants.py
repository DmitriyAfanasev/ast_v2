"""Независимый поиск допустимых модификаций одного семейства."""

import logging
import re
from collections.abc import Awaitable, Callable

from app.catalog.model_identity import is_catalog_variant, resolve_catalog_model
from app.domain.mercedes import e_class_search_indexes
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.trim import trim_name
from app.providers.base import (
    ProviderAccessRestricted,
    ProviderRequestRejected,
    ProviderUnavailable,
    matches,
)

log = logging.getLogger(__name__)


def engine_query(filters: CarSearchFilters) -> CarSearchFilters:
    """Строит запрос по марке и мощности, сохраняя исходные критерии для проверки карточек.

    :param filters: Условия поиска автомобиля.
    :returns: Условия подбора автомобиля.
    """
    filters = resolve_catalog_model(filters)
    if filters.model_year is not None:
        return filters.with_catalog_engine(None)
    engine = filters.catalog_engine
    if engine is None:
        return filters
    query = filters.model_copy()
    if (
        engine.power_hp
        and filters.generation is None
        and query.power_hp is None
        and not e_class_search_indexes(filters)
        and not is_catalog_variant(filters.brand, filters.model)
    ):
        query.model = None
    if not query.fuel_type and len(engine.marketplace_fuels) == 1:
        query.fuel_type = engine.marketplace_fuels[0]
    query.drive = query.drive or engine.drive
    return query


async def search_with_engine(
    filters: CarSearchFilters,
    search: Callable[[CarSearchFilters], Awaitable[list[CarListing]]],
) -> list[CarListing]:
    """Дополняет выдачу поиском по модели, если версия не видна среди найденных машин.

    :param filters: Условия поиска автомобиля.
    :param search: Операция поиска объявлений.
    :returns: Карточки объявлений в порядке выдачи.
    """
    filters = resolve_catalog_model(filters)
    query = engine_query(filters)
    if query.catalog_engine is None:
        return await search_e_class_variants(query, search)
    try:
        results = await search_e_class_variants(query, search)
    except ProviderRequestRejected as exc:
        if exc.status_code != 404:
            raise
        results = []
    if not query.model and filters.model:
        # Поиск по мощности охватывает всю марку. Чужие модели занимают лимит карточек.
        identity = CarSearchFilters(
            brand=filters.brand,
            model=filters.model,
            modification=filters.modification,
        )
        results = [car for car in results if matches(car, identity, allow_missing=True)]
    badge = filters.modification or filters.model or ""
    key = re.sub(r"[\s_-]+", "", badge.casefold())
    if results and (
        query.model
        or any(
            key in re.sub(r"[\s_-]+", "", f"{car.model} {car.title} {trim_name(car)}".casefold())
            for car in results
        )
    ):
        return results
    try:
        original = await search_e_class_variants(filters.with_catalog_engine(None), search)
    except ProviderAccessRestricted:
        raise
    except (ProviderUnavailable, TimeoutError):
        if not results:
            raise
        log.warning("Additional model search incomplete; retaining engine search candidates")
        return results
    seen = {car.external_id for car in original}
    return original + [car for car in results if car.external_id not in seen]


async def search_e_class_variants(
    filters: CarSearchFilters,
    search: Callable[[CarSearchFilters], Awaitable[list[CarListing]]],
) -> list[CarListing]:
    """Ищет каждый запрошенный индекс отдельно и объединяет карточки без дублей.

    :param filters: Условия поиска автомобиля.
    :param search: Операция поиска объявлений.
    :returns: Карточки объявлений в порядке выдачи.
    """
    indexes = e_class_search_indexes(filters)
    if len(indexes) < 2:
        return await search(filters)

    listings: dict[tuple[str, str], CarListing] = {}
    first_error: ProviderUnavailable | TimeoutError | None = None
    for index in indexes:
        variant = filters.model_copy(update={"modification": f"E {index}"})
        log.info("Searching Mercedes-Benz E-Class variant: index=%s", index)
        try:
            found = await search(variant)
        except (ProviderUnavailable, TimeoutError) as error:
            if first_error is None:
                first_error = error
            log.warning("Mercedes-Benz E-Class variant lookup failed: index=%s", index)
            continue
        log.info(
            "Mercedes-Benz E-Class variant search completed: index=%s found=%s", index, len(found)
        )
        for listing in found:
            listings.setdefault((listing.source, listing.external_id), listing)
    if not listings and first_error is not None:
        raise first_error
    return list(listings.values())
