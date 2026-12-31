"""Выбор источника оснащения с ограничением времени на поиск каталога."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.equipment import (
    equipment_identity,
    matching_equipment_listing,
    sufficient_equipment,
)

log = logging.getLogger(__name__)


class CatalogUnavailable(RuntimeError):
    """Каталог временно недоступен, разрешено использовать заводской список."""


@dataclass(frozen=True)
class CatalogEquipment:
    """Содержит только заводские опции сопоставимой версии и их источник.

    :ivar features: Опции для печати в КП.
    :ivar source_url: Ссылка на исходное объявление.
    """

    features: list[str]
    source_url: str

    def apply(self, listing: CarListing) -> CarListing:
        """Дополняет копию объявления с пометкой об источнике для PDF.

        :param listing: Карточка объявления.
        :returns: Карточка автомобиля с данными источника.
        """
        return listing.model_copy(
            update={
                "extra": {
                    **listing.extra,
                    "catalog_equipment": self.features,
                    "borrowed_equipment_source": self.source_url,
                },
            },
        )


async def find_reference(
    listing: CarListing,
    search: Callable[[CarSearchFilters], Awaitable[list[CarListing]]],
    detail: Callable[[str], Awaitable[CarListing | None]],
) -> CarListing | None:
    """Проверяет первые шесть результатов по порядку, уточняя только неполные карточки.

    :param listing: Карточка объявления.
    :param search: Операция поиска объявлений.
    :param detail: Подробная карточка.
    :returns: Карточка объявления, если есть, иначе None.
    """
    filters = CarSearchFilters(
        brand=listing.brand,
        model=listing.model,
        year_from=listing.year,
        year_to=listing.year,
        limit=20,
    )
    candidates = await search(filters)
    for candidate in candidates[:6]:
        if candidate.year != listing.year or not candidate.source_url:
            continue
        if matching_equipment_listing(listing, candidate):
            return candidate
        if candidate.extra.get("details_fetched_at"):
            continue
        full = await detail(candidate.source_url)
        if full is not None and matching_equipment_listing(listing, full):
            return full
    return None


@dataclass(frozen=True)
class SupplementEquipment:
    """Проверяет каталог только при нехватке подтверждённых опций.

    :ivar catalog: Справочник для проверки данных.
    :ivar standard: Стандартный вариант.
    :ivar timeout_seconds: Предельное время ожидания в секундах.
    """

    catalog: Callable[[CarListing], Awaitable[CatalogEquipment | None]]
    standard: Callable[[CarListing], tuple[str, ...]]
    timeout_seconds: float

    async def __call__(self, listing: CarListing) -> CarListing:
        """При нехватке опций проверяет каталог версии, затем заводскую базу модели.

        :param listing: Карточка объявления.
        :returns: Карточка автомобиля с данными источника.
        """
        if sufficient_equipment(listing):
            return listing
        if equipment_identity(listing) is not None:
            try:
                async with asyncio.timeout(self.timeout_seconds):
                    reference = await self.catalog(listing)
                    if reference is not None:
                        return reference.apply(listing)
            except (TimeoutError, CatalogUnavailable) as exc:
                log.warning("Каталог оснащения недоступен: %s", type(exc).__name__)
        standard = self.standard(listing)
        if not standard:
            return listing
        return listing.model_copy(
            update={
                "extra": {
                    **listing.extra,
                    "base_equipment": True,
                    "catalog_equipment": list(standard),
                },
            },
        )
