"""Загрузка объявлений Дрома через HTTP и Playwright."""

import asyncio
import logging
import re
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

from app.core.config import Settings, get_settings
from app.domain.errors import InvalidListing, InvalidProviderFilters
from app.domain.listing_data import merge_listing_data
from app.domain.location import requested_cities
from app.domain.mercedes import e_class_listing_index, e_class_search_indexes
from app.domain.publication import is_recent_publication, publication_sort_key
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.batch_tasks import gather_batch
from app.parsers.drom import parse_drom_html, validate_listing_url
from app.providers.base import (
    ProviderAccessRestricted,
    ProviderFailure,
    ProviderRequestRejected,
    ProviderUnavailable,
    matches,
    remember_listing_urls,
    remember_search_page,
)
from app.providers.browser_diagnostics import log_search_request
from app.providers.browser_pages import BrowserPageLoader
from app.providers.city_routes import search_city_pages
from app.providers.empty_search import is_empty_search
from app.providers.model_routes import (
    catalog_brand_slug,
    catalog_model_path,
    catalog_search_path,
    find_model_route,
)
from app.providers.request_spacing import wait_for_marketplace
from app.providers.search_variants import search_with_engine

log = logging.getLogger(__name__)
BASE_URL = "https://auto.drom.ru/"
FUEL_PATHS = {"petrol": "benzin", "diesel": "dizel", "hybrid": "hybrid", "electric": "electro"}
TRANSMISSION_IDS = {
    "automatic": ["2", "3", "4", "5"],
    "manual": ["1"],
    "robot": ["4"],
    "cvt": ["3"],
}
DRIVE_IDS = {"front": "1", "rear": "2", "full": "3"}
COLOR_IDS = {"black": ["1"], "white": ["12"], "grey": ["4", "16"], "silver": ["4", "16"]}
COLOR_PATHS = {"black": "color-black", "white": "color-white"}
DROM_IN_STOCK_PARAMS = {"whereabouts[]": "0", "unsold": "1"}


def build_brand_path(filters: CarSearchFilters, base_url: str = BASE_URL) -> tuple[str, str]:
    """Возвращает начальный путь марки и её нормализованное имя.

    :param filters: Условия поиска автомобиля.
    :param base_url: Базовый адрес сервиса.
    :returns: Путь марки и модели.
    """
    brand = catalog_brand_slug(filters.brand, "drom") or (filters.brand or "").casefold().replace(
        " ", "_"
    )
    if re.fullmatch(r"[a-z0-9][a-z0-9_-]*", brand):
        return base_url + brand + "/", brand
    return base_url, brand


def append_search_filters(filters: CarSearchFilters, path: str, brand_path: str) -> tuple[str, str]:
    """Добавляет категориальные фильтры и сортировку к пути модели и марки.

    :param filters: Условия поиска автомобиля.
    :param path: Путь к ресурсу.
    :param brand_path: Путь к странице марки.
    :returns: Путь и параметры запроса.
    """
    if filters.fuel_type in FUEL_PATHS:
        path += FUEL_PATHS[filters.fuel_type] + "/"
    if filters.vehicle_condition:
        path += filters.vehicle_condition + "/"
        brand_path += filters.vehicle_condition + "/"
    if (
        filters.year_from is not None
        and filters.year_from == filters.year_to
        and filters.catalog_engine is None
        and not filters.vehicle_condition
        and not filters.search_colors
        and filters.search_max_mileage_km is None
        and not filters.search_no_damage
        and not filters.search_in_stock
    ):
        path += f"year-{filters.year_from}/"
        brand_path += f"year-{filters.year_from}/"
        if filters.sort_by_price:
            path += "?order=price"
            brand_path += "?order=price"
        return path, brand_path
    params: dict[str, int | str | list[str]] = {}
    if filters.engine_volume_cm3:
        params["mv"] = str(filters.engine_volume_cm3 / 1000)
    elif bounds := filters.nominal_displacement_bounds:
        params["mv"], params["xv"] = (str(value / 1000) for value in bounds)
    if filters.power_hp is not None:
        params["minpower"] = str(filters.power_hp)
    if engine := filters.catalog_engine:
        if engine.power_hp and filters.power_hp is None:
            params["minpower"], params["maxpower"] = min(engine.power_hp), max(engine.power_hp)
        if engine.displacement_bounds and "mv" not in params:
            lower, upper = engine.displacement_bounds
            params["mv"], params["xv"] = str(lower / 1000), str(upper / 1000)
    if filters.transmission in TRANSMISSION_IDS:
        params["transmission[]"] = TRANSMISSION_IDS[filters.transmission]
    drive = DRIVE_IDS.get(filters.drive or "")
    if drive:
        params["privod"] = drive
    if filters.search_in_stock:
        params.update(DROM_IN_STOCK_PARAMS)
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
    colors = tuple(dict.fromkeys(filters.search_colors))
    color_path = COLOR_PATHS.get(colors[0]) if len(colors) == 1 else None
    if color_path:
        path += f"{color_path}/"
        brand_path += f"{color_path}/"
    elif colors and all(color in COLOR_IDS for color in colors):
        params["colorid[]"] = list(
            dict.fromkeys(code for color in colors for code in COLOR_IDS[color])
        )
    if params:
        query = "?" + urlencode(params, doseq=True)
        path += query
        brand_path += query
    return path, brand_path


def _drom_proxy(settings: Settings) -> httpx.Proxy | None:
    """Использует HTTP-прокси Авто.ру для выдачи и карточек Дрома.

    :param settings: Настройки приложения.
    :returns: Настройки прокси Дрома, если есть, иначе None.
    :raises ProviderUnavailable: Проверьте адрес HTTP-прокси для Дрома.
    """
    server = settings.auto_ru_proxy_server.strip()
    if not server:
        return None
    if "://" not in server:
        server = "http://" + server
    username = settings.auto_ru_proxy_username
    password = settings.auto_ru_proxy_password.get_secret_value()
    try:
        url = httpx.URL(server)
        if url.scheme not in ("http", "https") or not url.host:
            raise ValueError
        return httpx.Proxy(url, auth=(username, password) if username or password else None)
    except (httpx.InvalidURL, ValueError):
        raise ProviderUnavailable("Проверьте адрес HTTP-прокси для Дрома") from None


class DromProvider:
    """Ищет и импортирует объявления Drom через доступный транспорт.

    :cvar name: Имя для поиска или отображения.
    :cvar search_timeout_seconds: Лимит времени поиска в секундах.
    :ivar _transport: Транспорт запросов площадки.
    :ivar _require_active: Требовать ли активное объявление.
    :ivar _browser: Браузер текущего процесса.
    :ivar _urls: Адреса ресурсов в порядке обхода.
    :ivar _next_pages: Ссылки на следующие страницы.
    :ivar _detail_limit: Лимит подробных карточек.
    :ivar _search_html: Разметка поисковой выдачи.
    :ivar search_pages: Страницы поиска.
    :ivar search_details: Данные подробных карточек.
    """

    name = "drom"
    search_timeout_seconds = 120

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        require_active: bool = False,
    ) -> None:
        """Настраивает загрузчик и требование актуальности при чтении карточки.

        :param transport: Транспорт запросов площадки.
        :param require_active: Требовать ли активное объявление.
        """
        self._transport = transport
        self._require_active = require_active
        self._browser = BrowserPageLoader(host="auto.drom.ru", label="Drom")
        self._urls: dict[str, str] = {}
        self._next_pages: dict[str, str] = {}
        self._detail_limit = asyncio.Semaphore(2)
        self._search_html = ""
        self.search_pages: dict[str, str] | None = None
        self.search_details: dict[str, tuple[Decimal, CarListing]] | None = None

    async def _fetch(self, url: str, *, detail: bool = False) -> list[CarListing]:
        """Загружает страницу выдачи или объявления и разбирает её.

        :param url: Адрес ресурса.
        :param detail: Нужны ли подробные данные карточки.
        :returns: Карточки объявлений в порядке выдачи.
        :raises ProviderUnavailable: Площадка не вернула пригодный ответ.
        :raises ProviderAccessRestricted: Площадка ограничила доступ.
        :raises ProviderRequestRejected: Площадка отклонила запрос.
        """
        if not detail and self.search_pages is not None and url in self.search_pages:
            return self._parse_listings(self.search_pages[url], url, detail=False)
        if not detail:
            log_search_request("drom", url)
        await wait_for_marketplace("drom", get_settings())
        settings = get_settings() if self._transport is None else None
        if settings is not None and settings.marketplace_transport == "selenium":
            try:
                listings: list[CarListing] = []

                def validate(html: str) -> None:
                    """Разбирает HTML до закрытия браузера для диагностики ошибок.

                    :param html: Исходная разметка страницы.
                    """
                    listings.extend(self._parse_listings(html, url, detail=detail))

                await self._browser.load(url, validate=validate)
                return listings
            except (TimeoutError, ValueError, UnicodeError) as exc:
                raise ProviderUnavailable(
                    "Не удалось разобрать страницу Drom",
                    reason=ProviderFailure.LOAD,
                ) from exc
        try:
            async with (
                asyncio.timeout(22),
                httpx.AsyncClient(
                    timeout=20,
                    follow_redirects=False,
                    trust_env=False,
                    # Явный транспорт проверяет IP при импорте по ссылке и имеет приоритет.
                    transport=self._transport,
                    proxy=_drom_proxy(settings) if settings is not None else None,
                    headers={
                        "Accept": "text/html",
                    },
                ) as client,
            ):
                async with client.stream("GET", url) as response:
                    if response.status_code in {401, 403, 429, 439}:
                        log.warning("Drom access restricted: HTTP %s", response.status_code)
                        raise ProviderAccessRestricted(
                            f"Drom ограничил доступ (HTTP {response.status_code})",
                            status_code=response.status_code,
                            reason=ProviderFailure.HTTP,
                        )
                    if response.status_code != 200:
                        if 400 <= response.status_code < 500:
                            raise ProviderRequestRejected(
                                f"Drom отклонил запрос (HTTP {response.status_code})",
                                status_code=response.status_code,
                            )
                        raise ProviderUnavailable(
                            f"Drom недоступен (HTTP {response.status_code})",
                            status_code=response.status_code,
                            reason=ProviderFailure.HTTP,
                        )
                    if "text/html" not in response.headers.get("content-type", "").lower():
                        raise ProviderUnavailable(
                            "Drom вернул ответ вместо HTML",
                            reason=ProviderFailure.FORMAT,
                        )
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > 3_000_000:
                            raise ProviderUnavailable(
                                "HTML Drom превышает допустимый размер",
                                reason=ProviderFailure.SIZE,
                            )
                html = body.decode(response.encoding or "utf-8")
                if re.search(
                    r"<(?:title|h1)[^>]*>[^<]*"
                    r"(?:captcha|капч|доступ ограничен|проверка безопасности)"
                    r"|подтвердите, что вы не робот",
                    html,
                    re.IGNORECASE,
                ):
                    log.warning("Drom access restricted: security check")
                    raise ProviderAccessRestricted(
                        "Drom запросил проверку безопасности",
                        reason=ProviderFailure.CHALLENGE,
                    )
                return self._parse_listings(html, url, detail=detail)
        except httpx.ProxyError as exc:
            log.warning("Drom proxy connection failed")
            raise ProviderUnavailable("Не удалось подключиться к Дрому через прокси") from exc
        except (httpx.HTTPError, TimeoutError, ValueError, UnicodeError) as exc:
            log.warning(
                "Drom fetch failed url=%s detail=%s error=%s",
                url,
                detail,
                type(exc).__name__,
                exc_info=True,
            )
            raise ProviderUnavailable(
                f"Не удалось загрузить или разобрать публичный HTML Drom ({type(exc).__name__})",
                reason=ProviderFailure.LOAD,
            ) from exc

    def _parse_listings(
        self,
        html: str,
        url: str,
        *,
        detail: bool,
    ) -> list[CarListing]:
        """Разбирает HTML и запоминает ссылки и пагинацию.

        :param html: Исходная разметка страницы.
        :param url: Адрес ресурса.
        :param detail: Нужны ли подробные данные карточки.
        :returns: Карточки объявлений в порядке выдачи.
        """
        if not detail and is_empty_search(html, provider="drom"):
            self._search_html = html
            remember_search_page(self.search_pages, url, html)
            self._next_pages.pop(url, None)
            return []
        listings = parse_drom_html(
            html,
            page_url=url if detail else None,
            require_active=self._require_active,
        )
        if not detail:
            self._search_html = html
            remember_search_page(self.search_pages, url, html)
            parts = urlsplit(url)
            base_url = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
            match = re.fullmatch(
                r"(https://auto\.drom\.ru/(?:[a-z0-9_~-]+/)*?)(?:page(\d+)/)?", base_url
            )
            if match:
                next_path = f"{match[1]}page{int(match[2] or 1) + 1}/"
                if any(
                    urlsplit(urljoin(url, str(link.get("href", ""))))
                    ._replace(query="", fragment="")
                    .geturl()
                    == next_path
                    for link in BeautifulSoup(html, "html.parser").find_all("a", href=True)
                ):
                    self._next_pages[url] = next_path + (f"?{parts.query}" if parts.query else "")
        remember_listing_urls(self._urls, listings)
        return listings

    async def search(self, filters: CarSearchFilters) -> list[CarListing]:
        """Строит маршрут поиска, читает страницы и фильтрует карточки.

        :param filters: Условия поиска автомобиля.
        :returns: Карточки объявлений в порядке выдачи.
        :raises InvalidProviderFilters: Условия поиска не поддерживаются площадкой.
        """
        if (
            filters.price_min is not None or filters.price_max is not None
        ) and not filters.currency:
            raise InvalidProviderFilters("currency is required with price filters")
        if filters.countries and "RU" not in filters.countries:
            return []
        candidates = await search_with_engine(filters, self._search_variant)
        now = datetime.now(UTC)
        candidates.sort(
            key=(lambda listing: listing.price)
            if filters.sort_by_price
            else (lambda listing: publication_sort_key(listing.published_at, now=now))
        )
        return candidates[: filters.limit]

    async def _search_variant(self, filters: CarSearchFilters) -> list[CarListing]:
        """Читает выдачу по одному набору условий и проверяет период публикации.

        :param filters: Условия поиска автомобиля.
        :returns: Карточки объявлений в порядке выдачи.
        """
        http = self._transport is not None or get_settings().marketplace_transport == "http"
        parallel = http and len(requested_cities(filters.city)) > 1

        async def isolated_city(scoped: CarSearchFilters, slug: str | None) -> list[CarListing]:
            """Изолирует HTML маршрута и пагинацию каждого одновременного HTTP-запроса.

            :param scoped: Условия поиска автомобиля.
            :param slug: Сегмент пути площадки.
            :returns: Карточки объявлений в порядке выдачи.
            """
            adapter = DromProvider(transport=self._transport, require_active=self._require_active)
            adapter._detail_limit = self._detail_limit
            adapter.search_pages = self.search_pages
            adapter.search_details = self.search_details
            return await adapter._search_city(scoped, slug)

        candidates = await search_city_pages(
            filters,
            "drom",
            isolated_city if parallel else self._search_city,
            parallel=parallel,
        )
        if parallel:
            remember_listing_urls(self._urls, candidates)
        if e_class_search_indexes(filters) and filters.search_recent_days is not None:
            now = datetime.now(UTC)
            candidates = [
                listing
                for listing in candidates
                if is_recent_publication(listing.published_at, filters.search_recent_days, now=now)
            ]
        return candidates

    async def _search_city(self, filters: CarSearchFilters, slug: str | None) -> list[CarListing]:
        """Читает выдачу одного города, включая доступные страницы и подробности.

        :param filters: Условия поиска автомобиля.
        :param slug: Сегмент пути площадки.
        :returns: Карточки объявлений в порядке выдачи.
        """
        listings = await self._city_pages(filters, slug)
        return await self._enrich_results(filters, listings)

    async def _city_pages(self, filters: CarSearchFilters, slug: str | None) -> list[CarListing]:
        """Читает явные ссылки пагинации и сохраняет допустимую частичную выдачу.

        :param filters: Условия поиска автомобиля.
        :param slug: Сегмент пути площадки.
        :returns: Карточки объявлений в порядке выдачи.
        """
        base_url = f"{BASE_URL}{slug}/" if slug else BASE_URL
        path, brand = build_brand_path(filters, base_url)
        # Resolve model routes from the manufacturer's own public links.
        brand_path = path
        brand_listings = None
        if route := catalog_search_path(filters, "drom"):
            path = base_url + route + "/"
            family = catalog_model_path(
                filters.brand,
                filters.model,
                "drom",
                modification=filters.modification,
            )
            if (filters.model_year or filters.generation) and family and family != route:
                brand_path = base_url + family + "/"
        elif filters.model and brand_path != base_url:
            brand_listings = await self._fetch(brand_path)
            route = find_model_route(
                self._search_html, brand=brand, model=filters.model, provider="drom"
            )
            if route:
                path = base_url + route.removeprefix(BASE_URL)
            else:
                log.warning("Drom model route not found; searching brand page")
        path, brand_path = append_search_filters(filters, path, brand_path)
        try:
            listings = (
                brand_listings
                if path == brand_path
                and brand_listings is not None
                and (
                    path == base_url + brand + "/" or (not slug and filters.catalog_engine is None)
                )
                else await self._fetch(path)
            )
        except ProviderRequestRejected as exc:
            if exc.status_code != 404 or path == brand_path:
                raise
            # Model routes can differ from the site's displayed names. Retain
            # strict model matching on one broader manufacturer page instead.
            path = brand_path
            listings = await self._fetch(path)
        if (
            filters.model_year is not None
            or filters.generation is not None
            or filters.year_from is not None
            or filters.year_to is not None
        ):
            # Follow only explicit pagination links, with a firm bound on requests.
            for _ in range(4):
                next_page = self._next_pages.pop(path, None)
                if not next_page or len(listings) >= filters.limit:
                    break
                path = next_page
                try:
                    listings.extend(await self._fetch(path))
                except (ProviderAccessRestricted, ProviderRequestRejected):
                    raise
                except ProviderUnavailable:
                    # The site has already supplied price-ordered results. A later
                    # page must not erase a usable shortlist from previous pages.
                    local = filters.model_copy(update={"engine_volume_cm3": None})
                    available = [
                        item
                        for item in listings
                        if item.price > 0 and matches(item, local, allow_missing=True)
                    ]
                    if not filters.sort_by_price or len(available) < 5:
                        raise
                    log.warning(
                        "Drom pagination incomplete url=%s; retaining %s candidates "
                        "from earlier pages, comparison may be incomplete",
                        path,
                        len(available),
                        exc_info=True,
                    )
                    break
        return listings

    async def _enrich_results(
        self,
        filters: CarSearchFilters,
        listings: list[CarListing],
    ) -> list[CarListing]:
        """Уточняет параметры первых восьми карточек до отбора по модификации.

        :param filters: Условия поиска автомобиля.
        :param listings: Карточки объявлений для обработки.
        :returns: Карточки объявлений в порядке выдачи.
        """
        local_filters = filters.model_copy(update={"engine_volume_cm3": None})
        candidates = [
            listing for listing in listings if matches(listing, local_filters, allow_missing=True)
        ]
        indexes = e_class_search_indexes(filters)
        if indexes:
            candidates.sort(key=lambda listing: e_class_listing_index(listing) not in indexes)
        # Read at most eight primary detail pages, retaining the summary on a transient failure.
        restricted = asyncio.Event()

        async def read_detail(listing: CarListing) -> CarListing:
            """Догружает карточку объявления, сохраняя сводку при временном отказе.

            :param listing: Карточка объявления.
            :returns: Карточка автомобиля с данными источника.
            """
            if not listing.source_url:
                return listing
            async with self._detail_limit:
                if restricted.is_set():
                    return listing
                cache = self.search_details
                saved = cache.get(listing.source_url) if cache is not None else None
                if (
                    saved and saved[0] == listing.price
                    and saved[1].external_id == listing.external_id
                ):
                    return saved[1]
                try:
                    detail = await self.get_listing_by_url(listing.source_url)
                except ProviderAccessRestricted:
                    restricted.set()
                    raise
                except ProviderUnavailable:
                    return listing
            if (detail.source, detail.external_id) != (listing.source, listing.external_id):
                return listing
            incoming = detail.model_dump(mode="json")
            incoming["extra"]["details_fetched_at"] = datetime.now(UTC).isoformat()
            result = CarListing.model_validate(
                merge_listing_data(listing.model_dump(mode="json"), incoming)
            )
            if cache is not None:
                cache[listing.source_url] = listing.price, result
            return result

        candidates[:8] = await gather_batch(*(read_detail(car) for car in candidates[:8]))
        return [
            listing
            for listing in candidates
            if matches(listing, local_filters, allow_missing=True)
            and (not indexes or e_class_listing_index(listing) in indexes)
        ]

    async def get_listing_by_url(self, url: str) -> CarListing:
        """Проверяет ссылку и импортирует конкретное объявление.

        :param url: Адрес ресурса.
        :returns: Карточка автомобиля с данными источника.
        :raises ProviderUnavailable: Площадка не вернула пригодный ответ.
        """
        url = validate_listing_url(url)
        for listing in await self._fetch(url, detail=True):
            if listing.source_url == url:
                return listing
        raise ProviderUnavailable(
            "Drom не вернул объявление по указанной ссылке",
            reason=ProviderFailure.MISSING,
        )

    async def get_listing(self, listing_id: str) -> CarListing:
        """Импортирует ранее найденное объявление по идентификатору.

        :param listing_id: Идентификатор объявления на площадке.
        :returns: Карточка автомобиля с данными источника.
        :raises InvalidListing: Некорректный идентификатор Drom.
        :raises ProviderUnavailable: Для импорта Drom нужна полная ссылка на объявление.
        """
        if not re.fullmatch(r"[0-9]{6,12}", listing_id):
            raise InvalidListing("Некорректный идентификатор Drom")
        url = self._urls.get(listing_id)
        if url is None:
            raise ProviderUnavailable("Для импорта Drom нужна полная ссылка на объявление")
        return await self.get_listing_by_url(url)
