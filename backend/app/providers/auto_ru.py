"""Single-page public Auto.ru adapter with HTTP and Selenium transports."""

import asyncio
import re

import httpx

from app.core.config import get_settings
from app.domain.errors import InvalidListing
from app.domain.schemas import CarListing, CarSearchFilters
from app.parsers.auto_ru import parse_auto_ru_html, validate_listing_url
from app.providers.base import (
    ProviderAccessRestricted,
    ProviderRequestRejected,
    ProviderUnavailable,
    matches,
)
from app.providers.playwright_pages import VisibleAutoRuLoader
from app.providers.selenium_pages import SeleniumPageLoader

# Irregular model paths; ordinary ASCII names can be used as path components.
SLUGS = {
    "bmw": {"x5": "x5", "x3": "x3", "x6": "x6"},
    "audi": {"q5": "q5", "q7": "q7", "a6": "a6"},
    "toyota": {"camry": "camry", "rav4": "rav_4", "land cruiser": "land_cruiser"},
    "kia": {},
    "hyundai": {},
    "volkswagen": {},
    "ford": {},
}


class AutoRuProvider:
    name = "auto_ru"

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None):
        self._transport = transport
        self._browser = SeleniumPageLoader(host="auto.ru", label="Auto.ru")
        self._visible_browser = VisibleAutoRuLoader()
        self._urls: dict[str, str] = {}

    async def fetch_listings(self, url: str) -> list[CarListing]:
        if self._transport is None and get_settings().auto_ru_transport == "playwright":
            try:
                return self._parse_listings(await self._visible_browser.load(url), page_url=url)
            except (TimeoutError, ValueError, UnicodeError) as exc:
                raise ProviderUnavailable("Не удалось разобрать страницу Auto.ru") from exc
        if self._transport is None and get_settings().marketplace_transport == "selenium":
            try:
                html = await self._browser.load(url)
                return self._parse_listings(html, page_url=url)
            except (TimeoutError, ValueError, UnicodeError) as exc:
                raise ProviderUnavailable("Не удалось разобрать страницу Auto.ru") from exc
        try:
            async with asyncio.timeout(22):
                async with httpx.AsyncClient(
                    timeout=20,
                    follow_redirects=False,
                    trust_env=False,
                    transport=self._transport,
                    headers={
                        "Accept": "text/html",
                    },
                ) as client:
                    async with client.stream("GET", url) as response:
                        if response.status_code in {301, 302, 303, 307, 308} and "captcha" in (
                            response.headers.get("location", "").casefold()
                        ):
                            raise ProviderAccessRestricted(
                                "Auto.ru запросил CAPTCHA; поиск остановлен"
                            )
                        if response.status_code in {401, 403, 429}:
                            raise ProviderAccessRestricted(
                                f"Auto.ru ограничил доступ (HTTP {response.status_code})"
                            )
                        if 400 <= response.status_code < 500:
                            raise ProviderRequestRejected(
                                f"Auto.ru отклонил запрос (HTTP {response.status_code})",
                                status_code=response.status_code,
                            )
                        if response.status_code != 200:
                            raise ProviderUnavailable(
                                f"Auto.ru недоступен (HTTP {response.status_code}); "
                                "повторные запросы и обход ограничений не выполняются"
                            )
                        if "text/html" not in response.headers.get("content-type", "").lower():
                            raise ProviderUnavailable("Auto.ru вернул ответ вместо HTML")
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            body.extend(chunk)
                            if len(body) > 3_000_000:
                                raise ProviderUnavailable(
                                    "HTML Auto.ru превышает допустимый размер"
                                )
                    html = body.decode("utf-8")
                    if re.search(
                        r"<title[^>]*>[^<]*(?:captcha|капч|доступ ограничен)"
                        r"|подтвердите, что вы не робот",
                        html,
                        re.IGNORECASE,
                    ):
                        raise ProviderUnavailable("Auto.ru запросил CAPTCHA; обход не выполняется")
                    return self._parse_listings(html, page_url=url)
        except (httpx.HTTPError, TimeoutError, ValueError, UnicodeError) as exc:
            raise ProviderUnavailable(
                "Не удалось загрузить или разобрать публичный HTML Auto.ru"
            ) from exc

    def _parse_listings(self, html: str, *, page_url: str | None = None) -> list[CarListing]:
        listings = parse_auto_ru_html(html, page_url=page_url)
        for listing in listings:
            if listing.source_url is not None:
                self._urls[listing.external_id] = listing.source_url
        while len(self._urls) > 200:
            self._urls.pop(next(iter(self._urls)))
        return listings

    async def search(self, filters: CarSearchFilters) -> list[CarListing]:
        if (
            filters.price_min is not None or filters.price_max is not None
        ) and not filters.currency:
            raise InvalidListing("currency is required with price filters")
        if filters.countries and "RU" not in filters.countries:
            return []
        path = "https://auto.ru/cars/"
        brand = (filters.make or "").casefold()
        brand_slug = brand.replace("-", "_")
        model_name = (filters.model or "").casefold()
        if re.fullmatch(r"[a-z0-9][a-z0-9_]{0,59}", brand_slug):
            path += brand_slug + "/"
        brand_path = path
        model_slug = SLUGS.get(brand, {}).get(model_name)
        if model_slug is None and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,59}", model_name):
            model_slug = model_name.replace("-", "_")
        if brand_path != "https://auto.ru/cars/" and model_slug:
            path += model_slug + "/"
        # robots.txt disallows query URLs: all ranges are post-filtered.
        try:
            listings = await self.fetch_listings(path + "all/")
        except ProviderRequestRejected as exc:
            if exc.status_code != 404 or path == brand_path:
                raise
            listings = await self.fetch_listings(brand_path + "all/")
        return [listing for listing in listings if matches(listing, filters)][: filters.limit]

    async def get_listing_by_url(self, url: str) -> CarListing:
        url = validate_listing_url(url)
        listings = await self.fetch_listings(url)
        for listing in listings:
            if listing.source_url == url:
                return listing
        raise ProviderUnavailable("Auto.ru не вернул объявление по указанной ссылке")

    async def get_listing(self, listing_id: str) -> CarListing:
        if not re.fullmatch(r"[0-9]{8,16}-[a-zA-Z0-9]{6,32}", listing_id):
            raise InvalidListing("Некорректный идентификатор Auto.ru")
        url = self._urls.get(listing_id)
        if url is None:
            raise ProviderUnavailable(
                "Для импорта Auto.ru нужна полная ссылка: используйте get_listing_by_url(url)"
            )
        return await self.get_listing_by_url(url)
