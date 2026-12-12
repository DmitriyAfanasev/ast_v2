"""Независимый поиск допустимых модификаций одного семейства."""

import logging
from collections.abc import Awaitable, Callable

from app.domain.mercedes import e_class_search_indexes
from app.domain.schemas import CarListing, CarSearchFilters
from app.providers.base import ProviderUnavailable

log = logging.getLogger(__name__)


async def search_e_class_variants(
    filters: CarSearchFilters,
    search: Callable[[CarSearchFilters], Awaitable[list[CarListing]]],
) -> list[CarListing]:
    """Ищет каждый запрошенный индекс отдельно и объединяет карточки без дублей."""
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
