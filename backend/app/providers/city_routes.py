"""Построение городских путей в публичной выдаче площадок."""

import re
from collections.abc import Awaitable, Callable
from typing import Literal

from app.domain.location import CENTRAL_DISTRICT, requested_cities
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.batch_tasks import gather_batch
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
type CityProvider = Literal["auto_ru", "drom", "avito"]


def city_slug(city: str, provider: CityProvider) -> str | None:
    """Получает сегмент URL для нормализованного названия города.

    :param city: Населённый пункт поиска.
    :param provider: Источник объявлений.
    :returns: Обозначение города в URL, если есть, иначе None.
    """
    if city == CENTRAL_DISTRICT.casefold():
        return None
    overrides = _DROM_CITY_SLUGS if provider == "drom" else _AUTO_RU_CITY_SLUGS
    separator = "_" if provider == "avito" else "-"
    slug = overrides.get(city, city.translate(_CYRILLIC).replace(" ", separator))
    return slug if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,99}", slug) else None


async def search_city_pages(
    filters: CarSearchFilters,
    provider: CityProvider,
    search: Callable[[CarSearchFilters, str | None], Awaitable[list[CarListing]]],
    *,
    parallel: bool = False,
) -> list[CarListing]:
    """Запрашивает выдачу по каждому городу и объединяет объявления по идентификатору.

    :param filters: Условия поиска автомобиля.
    :param provider: Источник объявлений.
    :param search: Операция поиска объявлений.
    :param parallel: Число параллельных операций.
    :returns: Карточки объявлений в порядке выдачи.
    """
    cities = requested_cities(filters.city)
    if not cities:
        return await search(filters, None)

    async def load(city: str) -> list[CarListing]:
        """При отсутствии регионального маршрута проверяет общероссийскую выдачу.

        :param city: Населённый пункт поиска.
        :returns: Карточки объявлений в порядке выдачи.
        """
        scoped = filters.model_copy(update={"city": city})
        slug = city_slug(city, provider)
        try:
            return await search(scoped, slug)
        except ProviderRequestRejected as error:
            if slug is None or error.status_code != 404:
                raise
            return await search(scoped, None)

    listings: dict[str, CarListing] = {}
    width = 2 if parallel else 1
    for start in range(0, len(cities), width):
        batch = cities[start : start + width]
        if len(batch) == 1:
            groups = [await load(batch[0])]
        else:
            groups = await gather_batch(*(load(city) for city in batch))
        for group in groups:
            for listing in group:
                listings.setdefault(listing.external_id, listing)
    return list(listings.values())
