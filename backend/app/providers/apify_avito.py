"""Платная выдача Dami Studio для почтового поиска Авито."""

import logging
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

import httpx
from pydantic import BaseModel, Field, JsonValue, TypeAdapter, ValidationError

from app.core.config import Settings
from app.domain.errors import InvalidListing
from app.domain.listing_data import LISTING_IN_STOCK_FIELD
from app.domain.location import normalize_city, requested_cities
from app.domain.publication import parse_publication_date
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_exclusions import SELLER_NAME_FIELD
from app.parsers.avito import search_identity, validate_listing_url
from app.parsers.base import extract_vehicle_facts, mask_contacts
from app.providers.avito_catalog import avito_listing_model, avito_search_text
from app.providers.base import ProviderAccessRestricted, ProviderRequestRejected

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
type ApifyCache = dict[str, list[CarListing] | None]


class SearchInput(BaseModel):
    """Ограничивает передаваемые в Apify данные полями поиска, без текста письма."""

    query: str
    category: tuple[str, ...] = ("avtomobili",)
    region: tuple[str, ...] | None
    localOnly: bool = True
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
        }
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
        except ValueError:
            failed += 1
            continue
        found.setdefault(car.external_id, car)
    if failed:
        log.warning("Apify Avito rejected rows=%d accepted=%d", failed, len(found))
        if not found:
            raise ProviderRequestRejected("Apify не вернул корректную выдачу Авито")
    return list(found.values())


@dataclass(frozen=True)
class ApifyAvito:
    """Запрашивает выдачу по отдельной модели с ограничением расходов."""

    settings: Settings
    client: httpx.AsyncClient

    async def search(self, filters: CarSearchFilters, cache: ApifyCache) -> list[CarListing]:
        """Переиспользует одну выдачу при ослаблении локальных условий той же заявки."""
        token = self.settings.apify_token.get_secret_value().strip()
        if not token:
            raise ProviderAccessRestricted("Для поиска Авито через Apify нужен APIFY_TOKEN")
        payload = SearchInput(
            query=avito_search_text(filters),
            region=requested_cities(filters.city) or None,
            sort="cheapest" if filters.sort_by_price else "newest",
            maxItems=min(filters.limit, self.settings.apify_avito_max_items),
            minPrice=int(filters.price_min) if filters.price_min else None,
            maxPrice=int(filters.price_max) if filters.price_max is not None else None,
            postedWithinDays=filters.search_recent_days,
        )
        key = payload.model_dump_json(exclude_none=True)
        if key in cache:
            previous = cache[key]
            if previous is None:
                raise ProviderRequestRejected("Повтор платного запроса Apify пропущен")
            return previous
        if len(cache) >= self.settings.apify_avito_max_runs:
            raise ProviderAccessRestricted("Достигнут лимит запусков Apify для заявки")
        # После обрыва соединения запуск может продолжаться и тарифицироваться.
        cache[key] = None
        try:
            response = await self.client.post(
                _ROUTE,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                params={
                    "timeout": 100,
                    "maxTotalChargeUsd": self.settings.apify_avito_max_charge_usd,
                },
                content=key.encode(),
                timeout=110,
            )
            response.raise_for_status()
            cars = _parse_rows(response.content)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            error = (
                ProviderAccessRestricted
                if status in {401, 402, 403, 429}
                else ProviderRequestRejected
            )
            raise error("Ошибка HTTP при поиске через Apify", status_code=status) from exc
        except (httpx.HTTPError, ValidationError) as exc:
            raise ProviderRequestRejected("Не удалось получить выдачу Apify") from exc
        cache[key] = cars
        log.info("Apify Avito search completed listings=%d runs=%d", len(cars), len(cache))
        return cars
