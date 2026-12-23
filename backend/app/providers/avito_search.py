"""Поиск Авито с отдельным списком проверенных ссылок для каждой выдачи."""

import re
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from decimal import Decimal

from app.core.config import get_settings
from app.domain.errors import InvalidListing, InvalidProviderFilters
from app.domain.publication import is_recent_publication, publication_sort_key
from app.domain.schemas import CarListing, CarSearchFilters
from app.providers.apify_avito import ApifyAvito, ApifyCache
from app.providers.avito import AvitoProvider
from app.providers.base import matches
from app.providers.city_routes import search_city_pages
from app.providers.model_identity import resolve_catalog_model
from app.providers.search_variants import search_e_class_variants


class AvitoSearchProvider:
    """Хранит ссылки одной заявки независимо от общего браузера почтового воркера."""

    name = "avito"

    def __init__(
        self,
        browser: AvitoProvider | None = None,
        *,
        apify: ApifyAvito | None = None,
    ) -> None:
        """Принимает управляемый воркером браузер или открывает разовые сессии."""
        self._browser = browser
        self._apify = apify
        self.apify_cache: ApifyCache = {}
        self._urls: dict[str, str] = {}
        self._no_damage = False

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[AvitoProvider]:
        """Закрывает только собственный браузер, в том числе при отмене операции."""
        if self._browser is not None:
            yield self._browser
        else:
            async with aclosing(AvitoProvider(get_settings())) as browser:
                yield browser

    async def search(self, filters: CarSearchFilters) -> list[CarListing]:
        """Объединяет выдачу городов и оставляет ссылки для проверки и обновления карточек."""
        if (
            filters.price_min is not None or filters.price_max is not None
        ) and not filters.currency:
            raise InvalidProviderFilters("currency is required with price filters")
        if filters.countries and "RU" not in filters.countries:
            return []
        filters = resolve_catalog_model(filters)
        candidates = await search_e_class_variants(filters, self._search_variant)
        if filters.sort_by_price:
            candidates.sort(key=lambda listing: listing.price or Decimal("Infinity"))
        else:
            candidates.sort(key=lambda listing: publication_sort_key(listing.published_at))
        selected = candidates[: filters.limit]
        if self._apify is None:
            self._urls.clear()
        # У альтернативных моделей одной заявки общий провайдер загрузки карточек.
        self._urls.update({car.external_id: car.source_url for car in selected if car.source_url})
        self._no_damage = filters.search_no_damage
        return selected

    async def _search_variant(self, filters: CarSearchFilters) -> list[CarListing]:
        """Ищет одну модификацию по всем городам заявки."""
        if self._apify is not None:
            cars = await self._apify.search(filters, self.apify_cache)
            return [
                car
                for car in cars
                if car.country == "RU"
                and self._matches(car, filters)
                and not (filters.search_no_damage and re.search(r"\bбитый\b", car.title, re.I))
            ]
        return await search_city_pages(filters, "avito", self._search_city)

    @staticmethod
    def _matches(car: CarListing, filters: CarSearchFilters) -> bool:
        """Перепроверяет параметры выдачи независимо от применённых площадкой фильтров."""
        if not matches(car, filters, allow_missing=True):
            return False
        if (
            filters.search_max_mileage_km is not None
            and car.mileage_km is not None
            and car.mileage_km > filters.search_max_mileage_km
        ):
            return False
        return not filters.search_recent_days or is_recent_publication(
            car.published_at,
            filters.search_recent_days,
        )

    async def _search_city(self, filters: CarSearchFilters, slug: str | None) -> list[CarListing]:
        """Просматривает до пяти страниц по явному признаку продолжения выдачи."""
        found: dict[str, CarListing] = {}
        async with self._session() as browser:
            for number in range(1, 6):
                page = await browser.search_page(filters, slug, number)
                for car in page.listings:
                    if self._matches(car, filters):
                        found.setdefault(car.external_id, car)
                if not page.has_next or len(found) >= filters.limit:
                    break
        return list(found.values())

    async def get_listing(self, listing_id: str) -> CarListing:
        """Заново открывает только карточку из выдачи, включая перепроверку перед КП."""
        url = self._urls.get(listing_id)
        if not url:
            raise InvalidListing("Объявления нет в выдаче Авито")
        async with self._session() as browser:
            listing = await browser.get_listing_by_url(url)
        attrs = listing.extra.get("attributes")
        if self._no_damage and isinstance(attrs, dict):
            condition = str(attrs.get("Состояние", ""))
            if re.search(r"^(?:бит\w*|аварийн\w*|требует ремонта)\b", condition, re.I):
                raise InvalidListing("Автомобиль на Авито требует ремонта")
        return listing
