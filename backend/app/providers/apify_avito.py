"""Платная выдача Dami Studio для почтового поиска Авито."""

import asyncio
import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

import httpx
from pydantic import BaseModel, Field, JsonValue, TypeAdapter, ValidationError

from app.core.config import Settings
from app.domain.errors import InvalidListing, InvalidProviderFilters, ListingExcluded
from app.domain.listing_data import LISTING_IN_STOCK_FIELD
from app.domain.location import normalize_city, requested_cities
from app.domain.publication import (
    is_recent_publication,
    parse_publication_date,
    publication_sort_key,
)
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_exclusions import SELLER_NAME_FIELD
from app.parsers.avito import search_identity, validate_listing_url
from app.parsers.base import extract_vehicle_facts, mask_contacts
from app.providers.avito_catalog import avito_listing_model, avito_search_text
from app.providers.base import ProviderAccessRestricted, ProviderRequestRejected, matches
from app.providers.model_identity import resolve_catalog_model
from app.providers.omkar_avito import OmkarInput, parse_details
from app.providers.search_variants import search_e_class_variants

log = logging.getLogger(__name__)
_ROUTE = "actors/dami_studio~avito-listings-scraper/run-sync-get-dataset-items"
_ROWS = TypeAdapter(list[JsonValue])
# В общероссийской выдаче Авито встречаются и карточки из соседних стран.
_FOREIGN_CITIES = {
    "бишкек": "KG",
    "ош": "KG",
    "минск": "BY",
    "алматы": "KZ",
    "астана": "KZ",
    "ереван": "AM",
    "тбилиси": "GE",
}
_DETAILS = "actors/omkar-cloud~avito-scraper/run-sync-get-dataset-items"


class SearchInput(BaseModel):
    """Ограничивает передаваемые в Apify данные полями поиска, без текста письма."""

    query: str
    category: tuple[str, ...] = ("avtomobili",)
    region: tuple[str, ...] | None
    localOnly: bool
    sort: Literal["cheapest", "newest"]
    maxItems: int
    maxPagesPerSearch: int = 3
    skipNegotiablePrice: bool = True
    minPrice: int | None
    maxPrice: int | None
    postedWithinDays: int | None


class DamiAd(BaseModel):
    """Описывает данные выдачи, которые можно использовать до проверки карточки."""

    listingId: str = Field(coerce_numbers_to_str=True, pattern=r"^[0-9]{6,12}$")
    url: str
    title: str
    price: Decimal = Field(gt=0, allow_inf_nan=False)
    priceText: str | None = None
    currency: Literal["RUB"]
    location: str | None = None
    publishedAt: str | None = None
    params: str | None = None
    description: str | None = None
    sellerName: str | None = None
    sellerType: str | None = None
    badges: list[str] | None = None


def _listing(ad: DamiAd) -> CarListing:
    """Сверяет ID и ссылку, берёт большую из числовой цены и цены на карточке."""
    url = validate_listing_url(ad.url)
    if url.rsplit("_", 1)[1] != ad.listingId:
        raise InvalidListing("Идентификатор Авито не совпадает со ссылкой")
    title = " ".join(ad.title.split())
    brand, model = search_identity(title)
    amount = ad.price
    displayed = " ".join((ad.priceText or "").split())
    if displayed:
        match = re.fullmatch(r"(?:от )?(\d[\d ]*)\s*(?:₽|руб\.?|RUB)", displayed, re.I)
        if not match:
            raise InvalidListing("Неизвестный формат цены Авито")
        amount = max(amount, Decimal(match[1].replace(" ", "")))
    params = " ".join((ad.params or "").split())
    facts = extract_vehicle_facts(f"{title} {params}")
    year = re.search(r",\s*((?:19|20)\d{2})\b", title)
    description = mask_contacts(ad.description or "")
    labels = " ".join(ad.badges or [])
    extra: dict[str, JsonValue] = {
        SELLER_NAME_FIELD: mask_contacts(ad.sellerName or "") if ad.sellerType == "company" else "",
        "apify_price": str(ad.price),
        "apify_price_text": displayed,
    }
    if re.search(r"\b(?:под заказ|на заказ|в пути|нет в наличии)\b", labels, re.I) or re.search(
        r"\b(?:только под заказ|автомобиль (?:доступен под заказ|в пути)|нет в наличии)\b",
        description,
        re.I,
    ):
        extra[LISTING_IN_STOCK_FIELD] = False
    car = CarListing.model_validate(
        {
            **facts,
            "source": "avito",
            "external_id": ad.listingId,
            "source_url": url,
            "title": title,
            "brand": brand,
            "model": model,
            "year": int(year[1]) if year else None,
            "city": ad.location,
            "country": _FOREIGN_CITIES.get(normalize_city(ad.location or ""), "RU"),
            "currency": ad.currency,
            "price": amount,
            "published_at": parse_publication_date(ad.publishedAt),
            "description_original": description,
            "extra": extra,
        },
    )
    return car.model_copy(update={"model": avito_listing_model(car)})


def _parse_rows(content: bytes) -> list[CarListing]:
    """Отличает пустую выдачу от ошибок API и изолирует повреждённые карточки."""
    rows = _ROWS.validate_json(content)
    found: dict[str, CarListing] = {}
    failed = 0
    for row in rows:
        if isinstance(row, dict) and row.get("_diagnostic"):
            if row.get("errorCode") != "NO_RESULTS":
                failed += 1
            continue
        try:
            car = _listing(DamiAd.model_validate(row))
        except (InvalidListing, ValidationError):
            failed += 1
            continue
        found.setdefault(car.external_id, car)
    if failed:
        log.warning("Apify Avito rejected rows=%d accepted=%d", failed, len(found))
        if not found:
            raise ProviderRequestRejected("Apify не вернул корректную выдачу Авито")
    return list(found.values())


@dataclass
class ApifyBudget:
    """Разделяет лимиты платных запусков и кеш выдачи между попытками одной заявки."""

    searches: dict[str, list[CarListing] | None] = field(default_factory=dict)
    details: int = 0


@dataclass(frozen=True)
class ApifyAvito:
    """Выполняет ограниченный по времени и стоимости запуск без автоматических повторов."""

    settings: Settings
    client: httpx.AsyncClient

    async def run(self, payload: SearchInput | OmkarInput) -> bytes:
        """Передаёт только параметры поиска или ссылки на выбранные объявления."""
        token = self.settings.apify_token.get_secret_value().strip()
        if not token:
            raise ProviderAccessRestricted("Для поиска Авито через Apify нужен APIFY_TOKEN")
        search = isinstance(payload, SearchInput)
        timeout = 100 if search else 250
        try:
            response = await self.client.post(
                _ROUTE if search else _DETAILS,
                headers={"Authorization": f"Bearer {token}"},
                params={
                    "timeout": timeout,
                    "maxTotalChargeUsd": self.settings.apify_avito_max_charge_usd,
                },
                json=payload.model_dump(mode="json", exclude_none=True),
                timeout=timeout + 10,
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            error = (
                ProviderAccessRestricted
                if status in {401, 402, 403, 429}
                else ProviderRequestRejected
            )
            raise error("Ошибка HTTP при запуске Apify", status_code=status) from exc
        except httpx.HTTPError as exc:
            raise ProviderRequestRejected("Не удалось получить ответ Apify") from exc
        return response.content


class ApifySearchProvider:
    """Ищет через Dami, проверяет карточки через Omkar без доступа к браузеру."""

    name = "avito"

    def __init__(self, api: ApifyAvito) -> None:
        """Заводит индекс только для объявлений этого этапа поиска."""
        self.api = api
        self.budget = ApifyBudget()
        self._ads: dict[str, CarListing] = {}
        self._require_stock = False

    async def _page(self, payload: SearchInput) -> list[CarListing]:
        """Запоминает также неудачу: после таймаута платный запуск мог продолжиться."""
        if not self.api.settings.apify_token.get_secret_value().strip():
            raise ProviderAccessRestricted("Для поиска Авито через Apify нужен APIFY_TOKEN")
        cache = self.budget.searches
        key = payload.model_dump_json(exclude_none=True)
        if key in cache:
            previous = cache[key]
            if previous is None:
                raise ProviderRequestRejected("Повтор платного запроса Apify пропущен")
            return previous
        if len(cache) >= self.api.settings.apify_avito_max_runs:
            raise ProviderAccessRestricted("Достигнут лимит поисков Apify для заявки")
        cache[key] = None
        try:
            cars = _parse_rows(await self.api.run(payload))
        except ValidationError as exc:
            raise ProviderRequestRejected("Неверный формат выдачи Dami") from exc
        cache[key] = cars
        log.info("Dami Avito sort=%s listings=%d runs=%d", payload.sort, len(cars), len(cache))
        return cars

    async def _variant(self, filters: CarSearchFilters) -> list[CarListing]:
        """Собирает дешёвые и свежие объявления, повторно применяет локальные фильтры."""
        cities = requested_cities(filters.city)
        cheap = SearchInput(
            query=avito_search_text(filters),
            region=cities or None,
            localOnly=bool(cities),
            sort="cheapest",
            maxItems=min(filters.limit, 30),
            minPrice=int(filters.price_min) if filters.price_min is not None else None,
            maxPrice=int(filters.price_max) if filters.price_max is not None else None,
            postedWithinDays=filters.search_recent_days,
        )
        newest = cheap.model_copy(update={"sort": "newest", "maxItems": min(filters.limit, 20)})
        pages = await asyncio.gather(self._page(cheap), self._page(newest), return_exceptions=True)
        found: dict[str, CarListing] = {}
        failure = None
        for page in pages:
            if isinstance(page, (ProviderRequestRejected, ProviderAccessRestricted)):
                failure = page
                log.warning("Dami Avito search unavailable error=%s", type(page).__name__)
                continue
            if isinstance(page, BaseException):
                raise page
            for car in page:
                if car.country != "RU" or not matches(car, filters, allow_missing=True):
                    continue
                if filters.search_no_damage and re.search(r"\bбитый\b", car.title, re.I):
                    continue
                limit = filters.search_max_mileage_km
                if limit is not None and car.mileage_km is not None and car.mileage_km > limit:
                    continue
                if filters.search_recent_days and not is_recent_publication(
                    car.published_at, filters.search_recent_days,
                ):
                    continue
                found.setdefault(car.external_id, car)
        if failure and not found:
            raise failure
        return list(found.values())

    async def search(self, filters: CarSearchFilters) -> list[CarListing]:
        """Возвращает уникальные результаты, разрешая чтение только их карточек."""
        if filters.countries and "RU" not in filters.countries:
            return []
        has_price = filters.price_min is not None or filters.price_max is not None
        if has_price and not filters.currency:
            raise InvalidProviderFilters("currency is required with price filters")
        found = await search_e_class_variants(resolve_catalog_model(filters), self._variant)
        if filters.sort_by_price:
            found.sort(key=lambda car: car.price)
        else:
            found.sort(key=lambda car: publication_sort_key(car.published_at))
        selected = found[: min(filters.limit, 15)]
        self._ads.update({car.external_id: car for car in selected})
        self._require_stock = filters.search_in_stock
        return selected

    async def get_listings(self, ids: list[str]) -> dict[str, CarListing | ListingExcluded]:
        """Заново запрашивает до 15 карточек, включая проверку цены перед выдачей КП."""
        ads = {key: self._ads[key] for key in ids if key in self._ads}
        if not ads:
            return {}
        if len(ads) > 15:
            raise ProviderRequestRejected("Слишком большая партия Omkar")
        if self.budget.details >= self.api.settings.apify_omkar_max_runs:
            raise ProviderAccessRestricted("Достигнут лимит проверок Omkar для заявки")
        payload = OmkarInput(startUrls=[ad.source_url for ad in ads.values() if ad.source_url])
        self.budget.details += 1
        data = await self.api.run(payload)
        results = parse_details(data, ads, self._require_stock)
        log.info(
            "Omkar Avito requested=%d received=%d runs=%d",
            len(ads), len(results), self.budget.details,
        )
        return results

    async def get_listing(self, listing_id: str) -> CarListing:
        """Перепроверяет один автомобиль без кеша предыдущей цены."""
        detail = (await self.get_listings([listing_id])).get(listing_id)
        if isinstance(detail, ListingExcluded):
            raise detail
        if detail is None:
            raise InvalidListing("Авито не подтвердило карточку")
        return detail
