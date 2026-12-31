"""Загрузка объявлений Авто.ру через HTTP и Playwright."""

import asyncio
import logging
import re
from contextlib import AbstractAsyncContextManager
from urllib.parse import urlencode, urlsplit

import httpx

from app.core.config import get_settings
from app.domain.errors import InvalidListing
from app.domain.fuel import allows_petrol_hybrids
from app.domain.location import requested_cities
from app.domain.schemas import CarListing, CarSearchFilters
from app.parsers.auto_ru import parse_auto_ru_html, validate_listing_url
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
    auto_ru_generation_paths,
    catalog_brand_slug,
    catalog_model_path,
    catalog_search_path,
    find_model_route,
)
from app.providers.playwright_pages import AutoRuPage, VisibleAutoRuLoader
from app.providers.request_spacing import wait_for_marketplace
from app.providers.search_variants import search_with_engine

log = logging.getLogger(__name__)
BASE_PATH = "https://auto.ru/rossiya/cars/"
COLOR_CODES = {"black": "040001", "white": "FAFBFB", "grey": "97948F"}
ENGINE_PATHS = {
    "petrol": "engine-benzin",
    "diesel": "engine-dizel",
    "electric": "engine-electro",
}
TRANSMISSION_PATHS = {
    "automatic": "transmission-automatic",
    "manual": "transmission-manual",
    "robot": "transmission-robot",
    "cvt": "transmission-variator",
}
BODY_PATHS = {"suv", "внедорожник", "внедорожник 5 дв.", "внедорожник 5 дв"}
ENGINE_GROUPS = {"hybrid": "HYBRID"}
DRIVE_GROUPS = {"front": "FORWARD_CONTROL", "full": "ALL_WHEEL_DRIVE", "rear": "REAR_DRIVE"}
STEERING_GROUPS = {
    "left": "LEFT",
    "левый": "LEFT",
    "лев": "LEFT",
    "right": "RIGHT",
    "правый": "RIGHT",
    "прав": "RIGHT",
}


def build_brand_path(filters: CarSearchFilters, base_path: str = BASE_PATH) -> tuple[str, str]:
    """Возвращает базовый адрес выдачи и адрес страницы марки.

    :param filters: Условия поиска автомобиля.
    :param base_path: Базовый путь.
    :returns: Путь марки и модели.
    """
    brand = (filters.brand or "").casefold()
    brand_slug = catalog_brand_slug(filters.brand, "auto_ru") or brand.replace("-", "_")
    if filters.catalog_engine:
        brand_slug = brand_slug.replace(" ", "_")
    if re.fullmatch(r"[a-z0-9][a-z0-9_]{0,59}", brand_slug):
        return base_path, base_path + brand_slug + "/"
    return base_path, base_path


def search_section(filters: CarSearchFilters) -> str:
    """Выбирает секцию новых, подержанных или всех объявлений.

    :param filters: Условия поиска автомобиля.
    :returns: Раздел поиска.
    """
    if filters.vehicle_condition == "new":
        return "new"
    if filters.vehicle_condition == "used":
        return "used"
    return "all"


def search_suffix(filters: CarSearchFilters) -> str:
    """Строит сегменты пути категориальных фильтров в требуемом площадкой порядке.

    :param filters: Условия поиска автомобиля.
    :returns: Окончание пути поиска.
    """
    engine_path = (
        None if allows_petrol_hybrids(filters) else ENGINE_PATHS.get(filters.fuel_type or "")
    )
    transmission_path = TRANSMISSION_PATHS.get(filters.transmission or "")
    body_path = (
        "body-allroad_5_doors"
        if (filters.body_type or "").casefold().replace("ё", "е") in BODY_PATHS
        else None
    )
    # Auto.ru accepts these SEO filters in a specific order. In particular,
    # engine-benzin/transmission-robot returns 404 while the reverse works.
    segments = [segment for segment in (transmission_path, engine_path, body_path) if segment]
    return "/".join(segments) + "/" if segments else ""


def search_query(filters: CarSearchFilters) -> str:
    """Кодирует query-параметры поиска Auto.ru.

    :param filters: Условия поиска автомобиля.
    :returns: Строка запроса.
    """
    params: dict[str, str | int | list[str]] = {"with_discount": "false"}
    if filters.sort_by_price:
        params["sort"] = "price-asc"
    if filters.engine_volume_cm3:
        params["displacement_from"] = filters.engine_volume_cm3
    elif bounds := filters.nominal_displacement_bounds:
        params["displacement_from"], params["displacement_to"] = bounds
    if filters.power_hp is not None:
        params["power_from"] = str(filters.power_hp)
    if engine := filters.catalog_engine:
        if engine.power_hp and filters.power_hp is None:
            params["power_from"], params["power_to"] = min(engine.power_hp), max(engine.power_hp)
        if engine.displacement_bounds and "displacement_from" not in params:
            params["displacement_from"], params["displacement_to"] = engine.displacement_bounds
    engine_group = ENGINE_GROUPS.get(filters.fuel_type or "")
    drive = DRIVE_GROUPS.get(filters.drive or "")
    if allows_petrol_hybrids(filters):
        params["engine_group"] = ["GASOLINE", "HYBRID"]
    elif engine_group:
        params["engine_group"] = engine_group
    if drive:
        params["gear_type"] = drive
    steering = STEERING_GROUPS.get((filters.steering_wheel or "").casefold())
    if steering:
        params["steering_wheel"] = steering
    if filters.search_in_stock:
        params["in_stock"] = "IN_STOCK"
    if filters.search_no_damage:
        params["resolution_filter"] = "is_accidents_ok"
    if filters.search_recent_days is not None:
        params["top_days"] = filters.search_recent_days
    if filters.year_from is not None:
        params["year_from"] = filters.year_from
    if filters.year_to is not None:
        params["year_to"] = filters.year_to
    if filters.search_max_mileage_km is not None:
        params["km_age_to"] = filters.search_max_mileage_km
    if filters.search_colors and all(color in COLOR_CODES for color in filters.search_colors):
        params["color"] = [COLOR_CODES[color] for color in filters.search_colors]
    return "?" + urlencode(params, doseq=True) if params else ""


class AutoRuProvider:
    """Ищет и импортирует объявления Auto.ru через доступный транспорт.

    :cvar name: Имя для поиска или отображения.
    :ivar _transport: Транспорт запросов площадки.
    :ivar _browser: Браузер текущего процесса.
    :ivar _visible_browser: Браузер с видимым окном.
    :ivar _urls: Адреса ресурсов в порядке обхода.
    :ivar _search_html: Разметка поисковой выдачи.
    :ivar search_pages: Страницы поиска.
    """

    name = "auto_ru"

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        """Создаёт загрузчики и пустые индексы ссылок и выдачи.

        :param transport: Транспорт запросов площадки.
        """
        self._transport = transport
        self._browser = BrowserPageLoader(host="auto.ru", label="Auto.ru")
        self._visible_browser = VisibleAutoRuLoader()
        self._urls: dict[str, str] = {}
        self._search_html = ""
        self.search_pages: dict[str, str] | None = None

    def batch(self) -> AbstractAsyncContextManager[None]:
        """Ограничивает жизнь общего браузера серией загрузок одной заявки.

        :returns: Контекст совместной загрузки карточек.
        """
        return self._visible_browser.batch()

    async def fetch_listings(self, url: str) -> list[CarListing]:
        """Загружает страницу через Playwright или HTTP и разбирает карточки.

        :param url: Адрес ресурса.
        :returns: Карточки объявлений в порядке выдачи.
        :raises ProviderUnavailable: Не удалось разобрать страницу Auto.ru.
        """
        is_search = not re.search(r"/cars/(?:new/group|used/sale)/", urlsplit(url).path)
        if is_search and self.search_pages is not None and url in self.search_pages:
            return self._parse_listings(self.search_pages[url], page_url=url)
        if is_search:
            log_search_request("auto_ru", url)
        if self._transport is None and get_settings().auto_ru_transport == "playwright":
            try:
                listings: list[CarListing] = []

                def validate(page: AutoRuPage) -> None:
                    """Разбирает страницу до закрытия браузера для диагностики ошибок.

                    :param page: Страница площадки.
                    """
                    listings.extend(
                        self._parse_listings(
                            page.html,
                            page_url=url,
                            catalog_specs=page.catalog_specs,
                        )
                    )

                page = await self._visible_browser.load(url, validate=validate)
                if isinstance(page, AutoRuPage) and page.catalog_equipment:
                    for listing in listings:
                        if listing.source_url == url:
                            listing.extra["catalog_equipment"] = [*page.catalog_equipment]
                return listings
            except (TimeoutError, ValueError, UnicodeError) as exc:
                raise ProviderUnavailable(
                    "Не удалось разобрать страницу Auto.ru",
                    reason=ProviderFailure.LOAD,
                ) from exc
        await wait_for_marketplace("auto_ru", get_settings())
        if self._transport is None and get_settings().marketplace_transport == "selenium":
            try:
                browser_listings: list[CarListing] = []

                def validate_html(html: str) -> None:
                    """Разбирает HTML до закрытия браузера для диагностики ошибок.

                    :param html: Исходная разметка страницы.
                    """
                    browser_listings.extend(self._parse_listings(html, page_url=url))

                await self._browser.load(url, validate=validate_html)
                return browser_listings
            except (TimeoutError, ValueError, UnicodeError) as exc:
                raise ProviderUnavailable(
                    "Не удалось разобрать страницу Auto.ru",
                    reason=ProviderFailure.LOAD,
                ) from exc
        return await self._fetch_http(url)

    async def _fetch_http(self, url: str) -> list[CarListing]:
        """Читает ограниченный по размеру HTML через HTTP без перехода по редиректам.

        :param url: Адрес ресурса.
        :returns: Карточки объявлений в порядке выдачи.
        :raises ProviderAccessRestricted: Площадка ограничила доступ.
        :raises ProviderRequestRejected: Площадка отклонила запрос.
        :raises ProviderUnavailable: Площадка не вернула пригодный ответ.
        """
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
                                "Auto.ru запросил CAPTCHA; поиск остановлен",
                                reason=ProviderFailure.CHALLENGE,
                            )
                        if response.status_code in {401, 403, 429}:
                            raise ProviderAccessRestricted(
                                f"Auto.ru ограничил доступ (HTTP {response.status_code})",
                                status_code=response.status_code,
                                reason=ProviderFailure.HTTP,
                            )
                        if 400 <= response.status_code < 500:
                            raise ProviderRequestRejected(
                                f"Auto.ru отклонил запрос (HTTP {response.status_code})",
                                status_code=response.status_code,
                            )
                        if response.status_code != 200:
                            raise ProviderUnavailable(
                                f"Auto.ru недоступен (HTTP {response.status_code}); "
                                "повторные запросы и обход ограничений не выполняются",
                                status_code=response.status_code,
                                reason=ProviderFailure.HTTP,
                            )
                        if "text/html" not in response.headers.get("content-type", "").lower():
                            raise ProviderUnavailable(
                                "Auto.ru вернул ответ вместо HTML",
                                reason=ProviderFailure.FORMAT,
                            )
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            body.extend(chunk)
                            if len(body) > 3_000_000:
                                raise ProviderUnavailable(
                                    "HTML Auto.ru превышает допустимый размер",
                                    reason=ProviderFailure.SIZE,
                                )
                    html = body.decode("utf-8")
                    if re.search(
                        r"<title[^>]*>[^<]*(?:captcha|капч|доступ ограничен)"
                        r"|подтвердите, что вы не робот",
                        html,
                        re.IGNORECASE,
                    ):
                        raise ProviderAccessRestricted(
                            "Auto.ru запросил CAPTCHA; обход не выполняется",
                            reason=ProviderFailure.CHALLENGE,
                        )
                    return self._parse_listings(html, page_url=url)
        except (httpx.HTTPError, TimeoutError, ValueError, UnicodeError) as exc:
            raise ProviderUnavailable(
                "Не удалось загрузить или разобрать публичный HTML Auto.ru",
                reason=ProviderFailure.LOAD,
            ) from exc

    def _parse_listings(
        self,
        html: str,
        *,
        page_url: str | None = None,
        catalog_specs: dict[str, str] | None = None,
    ) -> list[CarListing]:
        """Разбирает HTML и запоминает ссылки и характеристики карточек.

        :param html: Исходная разметка страницы.
        :param page_url: Адрес страницы для разрешения ссылок.
        :param catalog_specs: Характеристики каталога.
        :returns: Карточки объявлений в порядке выдачи.
        """
        self._search_html = html
        path = urlsplit(page_url).path if page_url else ""
        if not re.search(r"/cars/(?:new/group|used/sale)/", path) and is_empty_search(
            html, provider="auto_ru"
        ):
            if page_url:
                remember_search_page(self.search_pages, page_url, html)
            log.info("Auto.ru search page recognized as empty")
            return []
        listings = parse_auto_ru_html(html, page_url=page_url)
        if page_url and not re.search(r"/cars/(?:new/group|used/sale)/", path):
            remember_search_page(self.search_pages, page_url, html)
        for listing in listings:
            if catalog_specs and listing.source_url == page_url:
                existing = listing.extra.get("catalog_specs")
                listing.extra["catalog_specs"] = {
                    **catalog_specs,
                    **(existing if isinstance(existing, dict) else {}),
                }
            if listing.source_url is not None:
                if "/cars/new/group/" in urlsplit(listing.source_url).path:
                    listing.extra["vehicle_condition"] = "new"
        remember_listing_urls(self._urls, listings)
        return listings

    async def search(self, filters: CarSearchFilters) -> list[CarListing]:
        """Строит адрес поиска, загружает выдачу и фильтрует результаты.

        :param filters: Условия поиска автомобиля.
        :returns: Карточки объявлений в порядке выдачи.
        :raises InvalidListing: Карточка не соответствует требованиям к объявлению.
        """
        if (
            filters.price_min is not None or filters.price_max is not None
        ) and not filters.currency:
            raise InvalidListing("currency is required with price filters")
        if filters.countries and "RU" not in filters.countries:
            return []
        async with self.batch():
            listings = await search_with_engine(filters, self._search_variant)
        if filters.sort_by_price:
            listings.sort(key=lambda listing: listing.price)
        return listings[: filters.limit]

    async def _search_variant(self, filters: CarSearchFilters) -> list[CarListing]:
        """Читает выдачу Авто.ру для одного набора условий.

        :param filters: Условия поиска автомобиля.
        :returns: Карточки объявлений в порядке выдачи.
        """
        http = self._transport is not None or (
            get_settings().auto_ru_transport == "default"
            and get_settings().marketplace_transport == "http"
        )
        parallel = http and len(requested_cities(filters.city)) > 1

        async def isolated_city(scoped: CarSearchFilters, slug: str | None) -> list[CarListing]:
            """Изолирует HTML маршрута и пагинацию каждого одновременного HTTP-запроса.

            :param scoped: Условия поиска автомобиля.
            :param slug: Сегмент пути площадки.
            :returns: Карточки объявлений в порядке выдачи.
            """
            adapter = AutoRuProvider(transport=self._transport)
            adapter.search_pages = self.search_pages
            return await adapter._search_city(scoped, slug)

        candidates = await search_city_pages(
            filters,
            "auto_ru",
            isolated_city if parallel else self._search_city,
            parallel=parallel,
        )
        if parallel:
            remember_listing_urls(self._urls, candidates)
        return candidates

    async def _search_city(self, filters: CarSearchFilters, slug: str | None) -> list[CarListing]:
        """Запрашивает выдачу города или явно указанную общероссийскую выдачу.

        :param filters: Условия поиска автомобиля.
        :param slug: Сегмент пути площадки.
        :returns: Карточки объявлений в порядке выдачи.
        """
        routes = tuple(dict.fromkeys(auto_ru_generation_paths(filters)))
        if not routes:
            return await self._search_page(filters, slug, catalog_search_path(filters, "auto_ru"))
        listings: dict[str, CarListing] = {}
        for route in routes:
            for listing in await self._search_page(filters, slug, route):
                listings.setdefault(listing.external_id, listing)
        return list(listings.values())

    async def _search_page(
        self,
        filters: CarSearchFilters,
        slug: str | None,
        route: str | None,
    ) -> list[CarListing]:
        """Читает страницу выпуска с возвратом к более общей выдаче при HTTP 404.

        :param filters: Условия поиска автомобиля.
        :param slug: Сегмент пути площадки.
        :param route: Маршрут запроса.
        :returns: Карточки объявлений в порядке выдачи.
        """
        base_path, brand_path = build_brand_path(
            filters,
            f"https://auto.ru/{slug}/cars/" if slug else BASE_PATH,
        )
        path = brand_path
        brand_slug = brand_path.removeprefix(base_path).strip("/")
        brand_listings = None
        if route:
            path = base_path + route + "/"
            brand_path = base_path + route.split("/", 1)[0] + "/"
            family = catalog_model_path(filters.brand, filters.model, "auto_ru")
            if family is not None and family != route:
                brand_path = base_path + family + "/"
        elif filters.model and brand_path != base_path:
            brand_listings = await self.fetch_listings(brand_path + "all/")
            route = find_model_route(
                self._search_html, brand=brand_slug, model=filters.model, provider="auto_ru"
            )
            if route:
                path = route.replace("https://auto.ru/cars/", base_path, 1)
            else:
                log.warning("Auto.ru model route not found; searching brand page")
        section = search_section(filters)
        query = search_query(filters)
        suffix = search_suffix(filters)
        search_path = path + section + "/" + suffix
        brand_search_path = brand_path + section + "/" + suffix
        try:
            listings = (
                brand_listings
                if path == brand_path
                and brand_listings is not None
                and section == "all"
                and not query
                else await self.fetch_listings(search_path + query)
            )
        except ProviderRequestRejected as exc:
            if exc.status_code != 404 or path == brand_path:
                raise
            listings = (
                brand_listings
                if brand_listings is not None and section == "all" and not query
                else await self.fetch_listings(brand_search_path + query)
            )
        local_filters = filters.model_copy(update={"engine_volume_cm3": None})
        matched = []
        for listing in listings:
            if matches(listing, local_filters, allow_missing=True):
                matched.append(listing)
            else:
                log.info(
                    "Auto.ru search candidate excluded id=%s model=%s title=%s transmission=%s",
                    listing.external_id,
                    listing.model,
                    listing.title[:120],
                    listing.transmission,
                )
        log.info(
            "Auto.ru search parsed=%s matched=%s returned=%s",
            len(listings),
            len(matched),
            min(len(matched), filters.limit),
        )
        return matched

    async def get_listing_by_url(self, url: str) -> CarListing:
        """Проверяет ссылку и импортирует конкретное объявление.

        :param url: Адрес ресурса.
        :returns: Карточка автомобиля с данными источника.
        :raises ProviderUnavailable: Площадка не вернула пригодный ответ.
        """
        url = validate_listing_url(url)
        listings = await self.fetch_listings(url)
        for listing in listings:
            if listing.source_url == url:
                return listing
        raise ProviderUnavailable(
            "Auto.ru не вернул объявление по указанной ссылке",
            reason=ProviderFailure.MISSING,
        )

    async def get_listing(self, listing_id: str) -> CarListing:
        """Импортирует ранее найденное объявление по идентификатору.

        :param listing_id: Идентификатор объявления на площадке.
        :returns: Карточка автомобиля с данными источника.
        :raises InvalidListing: Некорректный идентификатор Auto.ru.
        :raises ProviderUnavailable: Для импорта Auto.ru нужна полная ссылка: используйте
            get_listing_by_url(url).
        """
        if not re.fullmatch(r"[0-9]{8,16}-[a-zA-Z0-9]{6,32}", listing_id):
            raise InvalidListing("Некорректный идентификатор Auto.ru")
        url = self._urls.get(listing_id)
        if url is None:
            raise ProviderUnavailable(
                "Для импорта Auto.ru нужна полная ссылка: используйте get_listing_by_url(url)"
            )
        return await self.get_listing_by_url(url)
