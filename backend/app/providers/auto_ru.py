"""Single-page public Auto.ru adapter with HTTP and Selenium transports."""

import asyncio
import logging
import re
from urllib.parse import urlencode, urlsplit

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
from app.providers.model_routes import find_model_route
from app.providers.playwright_pages import AutoRuPage, VisibleAutoRuLoader
from app.providers.selenium_pages import SeleniumPageLoader

log = logging.getLogger(__name__)


class AutoRuProvider:
    name = "auto_ru"

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None):
        self._transport = transport
        self._browser = SeleniumPageLoader(host="auto.ru", label="Auto.ru")
        self._visible_browser = VisibleAutoRuLoader()
        self._urls: dict[str, str] = {}
        self._search_html = ""

    async def fetch_listings(self, url: str) -> list[CarListing]:
        if self._transport is None and get_settings().auto_ru_transport == "playwright":
            try:
                page = await self._visible_browser.load(url)
                listings = self._parse_listings(
                    page.html if isinstance(page, AutoRuPage) else page, page_url=url,
                    catalog_specs=page.catalog_specs if isinstance(page, AutoRuPage) else None,
                )
                if isinstance(page, AutoRuPage) and page.catalog_equipment:
                    for listing in listings:
                        if listing.source_url == url:
                            listing.extra["catalog_equipment"] = page.catalog_equipment
                return listings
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
                        raise ProviderAccessRestricted("Auto.ru запросил CAPTCHA; обход не выполняется")
                    return self._parse_listings(html, page_url=url)
        except (httpx.HTTPError, TimeoutError, ValueError, UnicodeError) as exc:
            raise ProviderUnavailable(
                "Не удалось загрузить или разобрать публичный HTML Auto.ru"
            ) from exc

    def _parse_listings(self, html: str, *, page_url: str | None = None,
                        catalog_specs: dict[str, str] | None = None) -> list[CarListing]:
        self._search_html = html
        listings = parse_auto_ru_html(html, page_url=page_url)
        for listing in listings:
            if catalog_specs and listing.source_url == page_url:
                existing = listing.extra.get("catalog_specs")
                listing.extra["catalog_specs"] = {
                    **catalog_specs, **(existing if isinstance(existing, dict) else {}),
                }
            if listing.source_url is not None:
                if "/cars/new/group/" in urlsplit(listing.source_url).path:
                    listing.extra["vehicle_condition"] = "new"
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
        # Without an explicit country region Auto.ru can silently choose a city
        # based on the browser's location, hiding listings from other regions.
        base_path = "https://auto.ru/rossiya/cars/"
        path = base_path
        brand = (filters.make or "").casefold()
        brand_slug = brand.replace("-", "_")
        if re.fullmatch(r"[a-z0-9][a-z0-9_]{0,59}", brand_slug):
            path += brand_slug + "/"
        brand_path = path
        brand_listings = None
        if filters.model and brand_path != base_path:
            brand_listings = await self.fetch_listings(brand_path + "all/")
            route = find_model_route(self._search_html, brand=brand_slug, model=filters.model,
                                     provider="auto_ru")
            if route:
                path = route.replace("https://auto.ru/cars/", base_path, 1)
            else:
                log.warning("Auto.ru model route not found; searching brand page")
        section = "new" if filters.vehicle_condition == "new" else "used" if filters.vehicle_condition == "used" else "all"
        year_params: dict = {"with_discount": "false"}
        if filters.sort_by_price:
            year_params["sort"] = "price-asc"
        if filters.engine_volume_cm3:
            year_params["displacement_from"] = max(0, filters.engine_volume_cm3 - 100)
            year_params["displacement_to"] = filters.engine_volume_cm3 + 100
        if filters.power_hp is not None:
            year_params["power_from"] = str(filters.power_hp)
            year_params["power_to"] = str(filters.power_hp)
        # Auto.ru's current UI represents common categorical filters as path
        # segments (for example /engine-benzin/transmission-robot/).
        engine_path = {
            "petrol": "engine-benzin",
            "diesel": "engine-dizel",
            "electric": "engine-electro",
        }.get(filters.fuel_type or "")
        transmission_path = {
            "automatic": "transmission-automatic",
            "manual": "transmission-manual",
            "robot": "transmission-robot",
            "cvt": "transmission-variator",
        }.get(filters.transmission or "")
        body_path = None
        if (filters.body_type or "").casefold().replace("ё", "е") in {
            "suv", "внедорожник", "внедорожник 5 дв.", "внедорожник 5 дв",
        }:
            body_path = "body-allroad_5_doors"
        # Auto.ru accepts these SEO filters in a specific order. In particular,
        # engine-benzin/transmission-robot returns 404 while the reverse works.
        search_segments = [segment for segment in (transmission_path, engine_path, body_path) if segment]
        engine = {"hybrid": "HYBRID"}.get(filters.fuel_type or "")
        drive = {"front": "FORWARD_CONTROL", "full": "ALL_WHEEL_DRIVE", "rear": "REAR_DRIVE"}.get(filters.drive or "")
        if engine:
            year_params["engine_group"] = engine
        if drive:
            year_params["gear_type"] = drive
        steering = {
            "left": "LEFT", "левый": "LEFT", "лев": "LEFT",
            "right": "RIGHT", "правый": "RIGHT", "прав": "RIGHT",
        }.get((filters.steering_wheel or "").casefold())
        if steering:
            year_params["steering_wheel"] = steering
        if filters.search_in_stock:
            year_params["in_stock"] = "IN_STOCK"
        if filters.search_no_damage:
            year_params["resolution_filter"] = "is_accidents_ok"
        if filters.search_recent_days is not None:
            year_params["top_days"] = filters.search_recent_days
        if filters.year_from is not None:
            year_params["year_from"] = filters.year_from
        if filters.year_to is not None:
            year_params["year_to"] = filters.year_to
        if filters.search_max_mileage_km is not None:
            year_params["km_age_to"] = filters.search_max_mileage_km
        colors = {"black": "040001", "white": "FAFBFB", "grey": "97948F"}
        if filters.search_colors and all(color in colors for color in filters.search_colors):
            year_params["color"] = [colors[color] for color in filters.search_colors]
        query = "?" + urlencode(year_params, doseq=True) if year_params else ""
        suffix = "/".join(search_segments) + "/" if search_segments else ""
        search_path = path + section + "/" + suffix
        brand_search_path = brand_path + section + "/" + suffix
        try:
            listings = (brand_listings if path == brand_path and brand_listings is not None and section == "all" and not query
                        else await self.fetch_listings(search_path + query))
        except ProviderRequestRejected as exc:
            if exc.status_code != 404 or path == brand_path:
                raise
            listings = (brand_listings if brand_listings is not None and section == "all" and not query
                        else await self.fetch_listings(brand_search_path + query))
        if filters.sort_by_price:
            listings.sort(key=lambda listing: listing.price)
        local_filters = filters.model_copy(update={"engine_volume_cm3": None})
        return [listing for listing in listings if matches(listing, local_filters, allow_missing=True)][: filters.limit]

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
