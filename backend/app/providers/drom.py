"""Bounded public Drom access with HTTP and Selenium transports."""

import asyncio
import logging
import re
from datetime import UTC, datetime
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

from app.core.config import get_settings
from app.domain.errors import InvalidListing, InvalidProviderFilters
from app.domain.listing_data import merge_listing_data
from app.domain.publication import publication_sort_key
from app.domain.schemas import CarListing, CarSearchFilters
from app.parsers.drom import parse_drom_html, validate_listing_url
from app.providers.base import (
    ProviderAccessRestricted,
    ProviderRequestRejected,
    ProviderUnavailable,
    matches,
)
from app.providers.model_routes import find_model_route
from app.providers.selenium_pages import SeleniumPageLoader

log = logging.getLogger(__name__)


class DromProvider:
    name = "drom"
    search_timeout_seconds = 120

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport
        self._browser = SeleniumPageLoader(host="auto.drom.ru", label="Drom")
        self._urls: dict[str, str] = {}
        self._next_pages: dict[str, str] = {}
        self._search_html = ""

    async def _fetch(self, url: str, *, detail: bool = False) -> list[CarListing]:
        if self._transport is None and get_settings().marketplace_transport == "selenium":
            try:
                html = await self._browser.load(url)
                return self._parse_listings(html, url, detail=detail)
            except (TimeoutError, ValueError, UnicodeError) as exc:
                raise ProviderUnavailable("Не удалось разобрать страницу Drom") from exc
        try:
            async with (
                asyncio.timeout(22),
                httpx.AsyncClient(
                    timeout=20,
                    follow_redirects=False,
                    trust_env=False,
                    transport=self._transport,
                    headers={
                        "Accept": "text/html",
                    },
                ) as client,
            ):
                async with client.stream("GET", url) as response:
                    if response.status_code in {401, 403, 429, 439}:
                        raise ProviderAccessRestricted(
                            f"Drom ограничил доступ (HTTP {response.status_code})"
                        )
                    if response.status_code != 200:
                        if 400 <= response.status_code < 500:
                            raise ProviderRequestRejected(
                                f"Drom отклонил запрос (HTTP {response.status_code})",
                                status_code=response.status_code,
                            )
                        raise ProviderUnavailable(f"Drom недоступен (HTTP {response.status_code})")
                    if "text/html" not in response.headers.get("content-type", "").lower():
                        raise ProviderUnavailable("Drom вернул ответ вместо HTML")
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > 3_000_000:
                            raise ProviderUnavailable("HTML Drom превышает допустимый размер")
                html = body.decode(response.encoding or "utf-8")
                if re.search(
                    r"<(?:title|h1)[^>]*>[^<]*"
                    r"(?:captcha|капч|доступ ограничен|проверка безопасности)"
                    r"|подтвердите, что вы не робот",
                    html,
                    re.IGNORECASE,
                ):
                    raise ProviderAccessRestricted("Drom запросил проверку безопасности")
                return self._parse_listings(html, url, detail=detail)
        except (httpx.HTTPError, TimeoutError, ValueError, UnicodeError) as exc:
            raise ProviderUnavailable(
                "Не удалось загрузить или разобрать публичный HTML Drom"
            ) from exc

    def _parse_listings(self, html: str, url: str, *, detail: bool) -> list[CarListing]:
        listings = parse_drom_html(html, page_url=url if detail else None)
        if not detail:
            self._search_html = html
            parts = urlsplit(url)
            base_url = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
            match = re.fullmatch(r"(https://auto\.drom\.ru/(?:[a-z0-9_-]+/)*?)(?:page(\d+)/)?", base_url)
            if match:
                next_path = f"{match[1]}page{int(match[2] or 1) + 1}/"
                if any(urlsplit(urljoin(url, str(link.get("href", ""))))._replace(query="", fragment="").geturl() == next_path for link in
                       BeautifulSoup(html, "html.parser").find_all("a", href=True)):
                    self._next_pages[url] = next_path + (f"?{parts.query}" if parts.query else "")
        for listing in listings:
            if listing.source_url:
                self._urls[listing.external_id] = listing.source_url
        while len(self._urls) > 200:
            self._urls.pop(next(iter(self._urls)))
        return listings

    async def search(self, filters: CarSearchFilters) -> list[CarListing]:
        if (
            filters.price_min is not None or filters.price_max is not None
        ) and not filters.currency:
            raise InvalidProviderFilters("currency is required with price filters")
        if filters.countries and "RU" not in filters.countries:
            return []
        path = "https://auto.drom.ru/"
        # Resolve model routes from the manufacturer's own public links.
        brand = (filters.brand or "").casefold().replace(" ", "_")
        brand_path = path
        brand_listings = None
        if re.fullmatch(r"[a-z0-9][a-z0-9_-]*", brand):
            path += brand + "/"
            brand_path = path
        if filters.model and brand_path != "https://auto.drom.ru/":
            brand_listings = await self._fetch(brand_path)
            route = find_model_route(self._search_html, brand=brand, model=filters.model,
                                     provider="drom")
            if route:
                path = route
            else:
                log.warning("Drom model route not found: brand=%s model=%s; searching brand page",
                            filters.brand, filters.model)
        if filters.vehicle_condition:
            path += filters.vehicle_condition + "/"
            brand_path += filters.vehicle_condition + "/"
        if (filters.year_from is not None and filters.year_from == filters.year_to
                and not filters.vehicle_condition and not filters.search_colors
                and filters.search_max_mileage_km is None and not filters.search_no_damage
                and not filters.search_in_stock):
            path += f"year-{filters.year_from}/"
            brand_path += f"year-{filters.year_from}/"
            if filters.sort_by_price:
                path += "?order=price"
                brand_path += "?order=price"
        else:
            params: dict[str, int | str | list[str]] = {}
            if filters.search_in_stock:
                params["whereabouts[]"] = ["0"]
            if filters.search_no_damage:
                params["damaged"] = "2"
            if filters.year_from is not None:
                params["minyear"] = filters.year_from
            if filters.year_to is not None:
                params["maxyear"] = filters.year_to
            if filters.search_max_mileage_km is not None:
                params["maxprobeg"] = filters.search_max_mileage_km
            if filters.sort_by_price:
                params["order"] = "price"
            color_ids = {"black": ["1"], "white": ["12"], "grey": ["4", "16"], "silver": ["4", "16"]}
            if filters.search_colors and all(color in color_ids for color in filters.search_colors):
                params["colorid[]"] = list(dict.fromkeys(
                    code for color in filters.search_colors for code in color_ids[color]
                ))
            if params:
                query = "?" + urlencode(params, doseq=True)
                path += query
                brand_path += query
        try:
            listings = (brand_listings if path == brand_path and brand_listings is not None
                        else await self._fetch(path))
        except ProviderRequestRejected as exc:
            if exc.status_code != 404 or path == brand_path:
                raise
            # Model routes can differ from the site's displayed names. Retain
            # strict model matching on one broader manufacturer page instead.
            path = brand_path
            listings = await self._fetch(path)
        if filters.year_from is not None or filters.year_to is not None:
            # Follow only explicit pagination links, with a firm bound on requests.
            for _ in range(4):
                next_page = self._next_pages.pop(path, None)
                if not next_page or len(listings) >= filters.limit:
                    break
                path = next_page
                listings.extend(await self._fetch(path))
        candidates = [
            listing for listing in listings if matches(listing, filters, allow_missing=True)
        ]
        # Read at most eight primary detail pages, retaining the summary on a transient failure.
        semaphore = asyncio.Semaphore(2)
        restricted = asyncio.Event()

        async def read_detail(listing: CarListing) -> CarListing:
            if not listing.source_url:
                return listing
            async with semaphore:
                if restricted.is_set():
                    return listing
                try:
                    detail = await self.get_listing_by_url(listing.source_url)
                except ProviderAccessRestricted:
                    restricted.set()
                    raise
                except ProviderUnavailable:
                    return listing
            incoming = detail.model_dump(mode="json")
            incoming["extra"]["details_fetched_at"] = datetime.now(UTC).isoformat()
            return CarListing.model_validate(
                merge_listing_data(listing.model_dump(mode="json"), incoming)
            )

        tasks = [asyncio.create_task(read_detail(listing)) for listing in candidates[:8]]
        try:
            candidates[: len(tasks)] = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        candidates = [listing for listing in candidates if matches(listing, filters)]
        now = datetime.now(UTC)
        candidates.sort(key=lambda listing: publication_sort_key(listing.published_at, now=now))
        return candidates[: filters.limit]

    async def get_listing_by_url(self, url: str) -> CarListing:
        url = validate_listing_url(url)
        for listing in await self._fetch(url, detail=True):
            if listing.source_url == url:
                return listing
        raise ProviderUnavailable("Drom не вернул объявление по указанной ссылке")

    async def get_listing(self, listing_id: str) -> CarListing:
        if not re.fullmatch(r"[0-9]{6,12}", listing_id):
            raise InvalidListing("Некорректный идентификатор Drom")
        url = self._urls.get(listing_id)
        if url is None:
            raise ProviderUnavailable("Для импорта Drom нужна полная ссылка на объявление")
        return await self.get_listing_by_url(url)
