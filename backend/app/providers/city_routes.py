"""Построение городских путей в публичной выдаче Дрома, Авто.ру и Авито."""

import re
from collections.abc import Awaitable, Callable
from typing import Literal

from app.domain.location import requested_cities
from app.domain.schemas import CarListing, CarSearchFilters
from app.providers.base import ProviderRequestRejected

_CYRILLIC = str.maketrans(
    dict(
        zip(
            "абвгдежзийклмнопрстуфхцчшщъыьэюя",
            (
                "a",
                "b",
                "v",
                "g",
                "d",
                "e",
                "zh",
                "z",
                "i",
                "y",
                "k",
                "l",
                "m",
                "n",
                "o",
                "p",
                "r",
                "s",
                "t",
                "u",
                "f",
                "h",
                "ts",
                "ch",
                "sh",
                "shch",
                "",
                "y",
                "",
                "e",
                "yu",
                "ya",
            ),
            strict=True,
        )
    )
)
_DROM_CITY_SLUGS = {"москва": "moscow", "санкт-петербург": "spb", "тольятти": "togliatti"}
_AUTO_RU_CITY_SLUGS = {"нижний новгород": "nizhniy_novgorod"}
_AVITO_CITY_SLUGS = {
    "москва": "moskva",
    "санкт-петербург": "sankt-peterburg",
    "нижний новгород": "nizhniy_novgorod",
}


def city_slug(city: str, provider: Literal["auto_ru", "drom", "avito"]) -> str | None:
    """Получает сегмент URL для нормализованного названия города."""
    overrides = {
        "auto_ru": _AUTO_RU_CITY_SLUGS,
        "drom": _DROM_CITY_SLUGS,
        "avito": _AVITO_CITY_SLUGS,
    }[provider]
    slug = overrides.get(city, city.translate(_CYRILLIC).replace(" ", "-"))
    return slug if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,99}", slug) else None


async def search_city_pages(
    filters: CarSearchFilters,
    provider: Literal["auto_ru", "drom", "avito"],
    search: Callable[[CarSearchFilters, str | None], Awaitable[list[CarListing]]],
) -> list[CarListing]:
    """Запрашивает выдачу по каждому городу и объединяет объявления по идентификатору."""
    cities = requested_cities(filters.city)
    if not cities:
        return await search(filters, None)
    listings: dict[str, CarListing] = {}
    for city in cities:
        scoped = filters.model_copy(update={"city": city})
        slug = city_slug(city, provider)
        try:
            found = await search(scoped, slug)
        except ProviderRequestRejected as error:
            if slug is None or error.status_code != 404:
                raise
            found = await search(scoped, None)
        for listing in found:
            listings.setdefault(listing.external_id, listing)
    return list(listings.values())
