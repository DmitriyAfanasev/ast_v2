"""Public browser search and listing import for Avito."""

from typing import Protocol

from app.core.config import get_settings
from app.domain.errors import InvalidProviderFilters
from app.domain.schemas import CarListing, CarSearchFilters
from app.parsers.avito import AvitoDocument, parse_avito_listing, validate_listing_url
from app.providers.avito_probe_selenium_browser import SeleniumAvitoBrowser
from app.providers.base import ProviderUnavailable, matches


class AvitoBrowser(Protocol):
    async def search(self, filters: CarSearchFilters) -> list[AvitoDocument]: ...

    async def get_listing(self, url: str) -> AvitoDocument: ...


class AvitoProvider:
    name = "avito"
    search_timeout_seconds = 100

    def __init__(self, *, browser: AvitoBrowser | None = None) -> None:
        if browser is None:
            if get_settings().avito_proxy_url:
                from app.providers.avito_browser import PlaywrightAvitoBrowser

                browser = PlaywrightAvitoBrowser()
            else:
                browser = SeleniumAvitoBrowser()
        self.browser = browser
        self._urls: dict[str, str] = {}

    async def search(self, filters: CarSearchFilters) -> list[CarListing]:
        if filters.countries and "RU" not in filters.countries:
            return []
        if (
            filters.price_min is not None or filters.price_max is not None
        ) and filters.currency != "RUB":
            raise InvalidProviderFilters("Для фильтра цены Авито укажите валюту RUB")
        try:
            cars = [
                parse_avito_listing(document) for document in await self.browser.search(filters)
            ]
        except ValueError as error:
            raise ProviderUnavailable("Изменилась разметка карточки Авито") from error
        cars = [car for car in cars if matches(car, filters)][: filters.limit]
        self._urls = {car.external_id: car.source_url for car in cars if car.source_url}
        return cars

    async def get_listing_by_url(self, url: str) -> CarListing:
        url = validate_listing_url(url)
        document = await self.browser.get_listing(url)
        if validate_listing_url(document.url) != url:
            raise ProviderUnavailable("Авито вернул другое объявление")
        return parse_avito_listing(document)

    async def get_listing(self, listing_id: str) -> CarListing:
        url = self._urls.get(listing_id)
        if url is None:
            raise ProviderUnavailable("Для импорта Авито нужна полная ссылка на объявление")
        return await self.get_listing_by_url(url)
