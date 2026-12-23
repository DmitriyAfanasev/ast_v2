"""Поиск по Автонике и проверка карточек на площадке или через adActual."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from app.domain.errors import InvalidListing
from app.domain.publication import RECENT_DAYS, is_recent_publication
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_exclusions import SELLER_NAME_FIELD
from app.domain.taxonomy import matches_model_name, normalize_taxonomy
from app.domain.vehicle_request import engine_volume
from app.parsers.location import parse_city
from app.providers.avtonika import (
    AvtonikaAd,
    AvtonikaProvider,
    _candidate_matches,
    _listing,
    _publication,
)
from app.providers.base import ProviderAccessRestricted, ProviderUnavailable
from app.quotes.links import resolve_link
from app.ready.market_facts import attributes
from app.ready.models import AVTONIKA_DOMAINS, Source
from app.services.offer_cards import _excluded_location

log = logging.getLogger(__name__)


def catalog_query(filters: CarSearchFilters, source: Source) -> CarSearchFilters:
    """Учитывает названия семейств Автоники, сохраняя исходные условия для проверки."""
    if filters.brand == "Mercedes-Benz" and filters.model == "S-Class":
        return filters.model_copy(update={"model": "S-Класс"})
    if source == "auto_ru" and filters.brand == "Porsche" and filters.model == "Cayenne Coupe":
        return filters.model_copy(update={"model": "Cayenne"})
    return filters


def identify_coupe(row: CarListing, body: str | None) -> None:
    """Различает Cayenne и Cayenne Coupe по явному типу кузова или заголовку."""
    if row.brand == "Porsche" and matches_model_name(
        row.brand,
        "Cayenne Coupe",
        row.model,
        f"{row.title} {body or ''}",
    ):
        row.model = "Cayenne Coupe"


@dataclass
class CatalogSearch:
    """Хранит ссылки одной выдачи и обращается за деталями только к её площадке."""

    name = "avtonika"
    source: Source
    api: AvtonikaProvider
    load: Callable[[str], Awaitable[CarListing]]
    interval: float
    rows: dict[str, CarListing] = field(default_factory=dict, init=False)
    partial: bool = field(default=False, init=False)
    via_api: bool = field(default=False, init=False)
    restricted: ProviderAccessRestricted | None = field(default=None, init=False)
    ads: dict[str, AvtonikaAd] = field(default_factory=dict, init=False)

    async def search(self, filters: CarSearchFilters) -> list[CarListing]:
        """Читает страницы до границы свежести, затем ограничивает выборку по цене."""
        self.rows.clear()
        self.ads.clear()
        self.partial = False
        query = catalog_query(filters, self.source)
        days = min(filters.search_recent_days or RECENT_DAYS, RECENT_DAYS)
        now = datetime.now(UTC)
        offset = 0
        urls: set[str] = set()
        while True:
            if offset:
                await asyncio.sleep(self.interval)
            try:
                page = await self.api.search_page(
                    query,
                    AVTONIKA_DOMAINS[self.source],
                    offset,
                    60,
                )
            except ProviderAccessRestricted:
                raise
            except ProviderUnavailable:
                if not self.rows:
                    raise
                self.partial = True
                break
            if not page.ads:
                self.partial = offset < page.count
                break
            for ad in page.ads:
                if ad.damaged != 0 or ad.onorder != 0:
                    continue
                if re.search(
                    r"\b(?:минск|минская область|беларусь)\b",
                    f"{ad.region or ''} {ad.address or ''}",
                    re.I,
                ):
                    continue
                try:
                    row = _listing(ad, marketplace=self.source)
                except ValueError:
                    self.partial = True
                    continue
                if not row.source_url or row.source_url in urls or _excluded_location(row):
                    continue
                if not is_recent_publication(row.published_at, days, now=now):
                    continue
                row.color = normalize_taxonomy("color", row.color)
                identify_coupe(row, ad.body)
                if not _candidate_matches(row, filters):
                    continue
                urls.add(row.source_url)
                self.rows[row.external_id] = row
                if self.source == "avito":
                    self.ads[row.external_id] = ad
            offset += len(page.ads)
            last = _publication(page.ads[-1].dt)
            if offset >= page.count or (last and last < now - timedelta(days=days)):
                break
        ordered = sorted(self.rows.values(), key=lambda row: (row.price, row.external_id))
        if self.via_api:
            # При ограниченном числе проверок первыми уточняем явное наличие.
            ordered.sort(key=lambda row: "в наличии" not in row.description_original.casefold())
        return ordered[: filters.limit]

    async def load_avito(self, listing_id: str) -> CarListing:
        """Получает свежую цену и статус без обращения к ограничившему доступ Авито."""
        ad = self.ads[listing_id]
        detail = await self.api.verify_avito(ad, require_stock=True)
        city = parse_city(ad.address) or parse_city(ad.region)
        return detail.model_copy(update={"source": "avito", "city": city})

    async def get_listing(self, listing_id: str) -> CarListing:
        """Сверяет ссылку и после HTTP 429 использует только API до конца выдачи Авито."""
        row = self.rows.get(listing_id)
        if not row or not row.source_url:
            raise InvalidListing("Объявление отсутствует в выдаче Автоники")
        if self.source == "avito" and self.via_api:
            live = await self.load_avito(listing_id)
        else:
            try:
                live = await self.load(row.source_url)
            except ProviderAccessRestricted as exc:
                if self.source != "avito" or exc.status_code != 429:
                    raise
                self.via_api = True
                self.restricted = exc
                log.warning("Авито вернуло 429, переключение на проверку через Автонику")
                live = await self.load_avito(listing_id)
        if live.source != self.source or resolve_link(live.source_url or "") != (
            self.source,
            row.source_url,
        ):
            raise InvalidListing("Площадка вернула другое объявление")
        if live.price <= 0 or live.demonstration:
            raise InvalidListing("Нет актуальной цены объявления")
        if row.brand == "Porsche" and row.model == "Cayenne Coupe":
            identify_coupe(live, attributes(row).get("кузов"))
        vin = (live.vin or "").upper()
        if re.fullmatch("[A-HJ-NPR-Z0-9]{17}", vin):
            if row.vin and row.vin != vin:
                raise InvalidListing("В объявлении изменился VIN")
        else:
            vin = row.vin or ""
        extra = dict(live.extra)
        extra["avtonika_damaged"] = False
        if not extra.get(SELLER_NAME_FIELD):
            extra[SELLER_NAME_FIELD] = row.extra.get(SELLER_NAME_FIELD)
        dates = [d for d in (live.published_at, row.published_at) if d]
        if not dates or max(dates) > datetime.now(UTC):
            raise InvalidListing("Дата публикации не подтверждена")
        return live.model_copy(
            update={
                "external_id": listing_id,
                "mileage_km": live.mileage_km if live.mileage_km is not None else row.mileage_km,
                "engine_volume_cm3": engine_volume(live) or row.engine_volume_cm3,
                "photos": live.photos or row.photos,
                "vin": vin or None,
                "published_at": min(dates),
                "extra": extra,
            },
        )
