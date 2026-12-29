"""Загрузка подробностей, ранжирование карточек и причины отклонений."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, field
from decimal import Decimal

import httpx

from app.domain.errors import InvalidListing, ListingExcluded
from app.domain.generations import matches_generation
from app.domain.listing_data import is_out_of_stock, merge_listing_data
from app.domain.location import is_excluded_location, matches_listing_city
from app.domain.markup import Markup
from app.domain.offer_calculation import exceeds_offer_limit
from app.domain.publication import RECENT_DAYS, is_recent_publication
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_exclusions import SellerMatchType, SellerRules
from app.domain.vehicle_request import matches_model_year
from app.providers.base import BatchDetailProvider, Provider, ProviderUnavailable
from app.providers.browser_profile import detail_timeout
from app.providers.registry import detail_batch
from app.quotes.links import resolve_link
from app.services.leasing_selection import (
    LeasingCandidate,
    VatStatus,
    final_price,
    listing_rejections,
    listing_vat,
    matches_mercedes_diesel,
    matches_required_evidence,
    preference_score,
    score_listing,
)
from app.services.marketplace_search import SearchResult
from app.services.offer_diagnostics import (
    OfferDiagnostics,
    describe_filter_rejection,
    describe_interior_rejection,
)
from app.services.provider_retry import retry_delay

log = logging.getLogger(__name__)


OUT_OF_STOCK_REASON = "Автомобиль снят с продажи или недоступен из наличия."
MAX_DETAIL_CANDIDATES = 15


def seller_exclusion_reason(listing: CarListing, rules: SellerRules) -> str | None:
    """Поясняет срабатывание правила без публикации имени продавца."""
    match_type = rules.match(listing)
    if match_type == SellerMatchType.WORD_PREFIX:
        return "Организация продавца исключена из подбора. Совпало начало названия."
    if match_type == SellerMatchType.EXACT:
        return "Организация продавца исключена из подбора."
    return None


def _excluded_location(listing: CarListing) -> bool:
    """Проверяет местоположение объявления по общему списку исключений."""
    return is_excluded_location(listing.city)


def _outside_production_year(listing: CarListing, filters: CarSearchFilters) -> bool:
    """Отсекает известный год вне диапазона, оставляя неполные карточки для уточнения."""
    return listing.year is not None and (
        (filters.year_from is not None and listing.year < filters.year_from)
        or (filters.year_to is not None and listing.year > filters.year_to)
    )


def _listing_key(url: str | None) -> tuple[str, str] | None:
    """Сверяет объявления по площадке и публичному ID, включая выдачу Автоники."""
    if not url:
        return None
    try:
        platform, canonical = resolve_link(re.sub(r"^http://", "https://", url, flags=re.I))
    except InvalidListing:
        return None
    slug = canonical.rstrip("/").rsplit("/", 1)[-1]
    return platform, slug.rsplit("_", 1)[-1] if platform == "avito" else slug


def _prioritize_details(
    results: dict[str, SearchResult],
    filters: CarSearchFilters,
    diagnostics: OfferDiagnostics,
    excluded_sellers: SellerRules = SellerRules(),
    *,
    vat: Decimal = Decimal(0),
    markup: Markup = Markup(),
    excluded_keys: frozenset[tuple[str, str]] = frozenset(),
) -> list[tuple[Provider, CarListing]]:
    """Сортирует подходящую выдачу по модельному году и оценке цены КП."""
    available: dict[tuple[str, str], tuple[Provider, CarListing]] = {}
    for provider, listings in results.values():
        for listing in listings:
            diagnostics.observe(listing)
            key = listing.source, listing.external_id
            if key in excluded_keys or key in available:
                continue
            if seller_reason := seller_exclusion_reason(listing, excluded_sellers):
                diagnostics.observe(listing, reason=seller_reason)
                continue
            if _excluded_location(listing):
                diagnostics.observe(listing, reason="Местоположение исключено из подбора.")
                continue
            if is_out_of_stock(listing):
                diagnostics.observe(listing, reason=OUT_OF_STOCK_REASON)
                continue
            if _outside_production_year(listing, filters):
                diagnostics.observe(
                    listing,
                    reason=f"Год выпуска {listing.year} не соответствует заявке.",
                )
                log.info(
                    "Leasing candidate source=%s id=%s url=%s rejected before details: "
                    "year=%s requested=%s..%s",
                    listing.source,
                    listing.external_id,
                    listing.source_url,
                    listing.year,
                    filters.year_from,
                    filters.year_to,
                )
                continue
            if (
                filters.vehicle_condition == "used"
                and listing.extra.get("vehicle_condition") == "new"
            ):
                diagnostics.observe(listing, reason=describe_filter_rejection(["vehicle_condition"]))
                continue
            if listing.currency != "RUB" or listing.price <= 0:
                diagnostics.record_skip(listing, "Нет положительной цены в рублях.")
                continue
            if exceeds_offer_limit(listing.price, filters.budget_rub):
                diagnostics.observe(listing, reason="Цена объявления выше бюджета на 15% или более.")
                continue
            available[key] = provider, listing

    def priority(
        item: tuple[Provider, CarListing],
    ) -> tuple[bool, bool, bool, bool, Decimal, bool, str, str]:
        """Оставляет шанс уточнить НДС даже при предварительном превышении бюджета."""
        car = item[1]
        status = listing_vat(car)
        price = final_price(LeasingCandidate(car, status, Decimal(0)), vat, markup)
        return (
            bool(filters.city and not matches_listing_city(car, filters.city)),
            filters.budget_rub is not None and price > filters.budget_rub,
            not matches_model_year(car, filters),
            filters.model_year is not None and not matches_mercedes_diesel(car, filters),
            price,
            status != VatStatus.INCLUDED,
            car.source,
            car.external_id,
        )

    return sorted(available.values(), key=priority)


def _detail_batches(
    ranked: list[tuple[Provider, CarListing]],
    markup: Markup,
) -> Iterator[tuple[list[tuple[Provider, CarListing]], Decimal | None]]:
    """Даёт партии и нижнюю границу цены оставшихся машин при включённом НДС."""
    if not ranked:
        # При расширении условий проверяем уже загруженные карточки даже без новых.
        yield [], None
    for start in range(0, len(ranked), MAX_DETAIL_CANDIDATES):
        end = start + MAX_DETAIL_CANDIDATES
        lowest = min((car.price for _, car in ranked[end:]), default=None)
        yield ranked[start:end], None if lowest is None else lowest + markup.amount(lowest)


@dataclass(frozen=True)
class _ExcludedDetail:
    """Передаёт причину отсева отдельно от технического сбоя загрузки."""

    reason: str


async def _load_group(
    provider: BatchDetailProvider,
    listings: list[CarListing],
    limit: asyncio.Semaphore,
) -> dict[str, CarListing | _ExcludedDetail]:
    """Загружает одним запросом до 15 машин без повтора при частичном ответе."""
    loaded: dict[str, CarListing | _ExcludedDetail] = {}
    for start in range(0, len(listings), MAX_DETAIL_CANDIDATES):
        batch = listings[start:start + MAX_DETAIL_CANDIDATES]
        try:
            # До 260 секунд на Omkar и две прямые проверки по 30 секунд.
            async with limit, asyncio.timeout(330):
                details = await provider.get_listings([car.external_id for car in batch])
        except (ProviderUnavailable, TimeoutError) as exc:
            log.warning(
                "Leasing batch unavailable source=%s count=%d error=%s",
                batch[0].source, len(batch), type(exc).__name__,
            )
            continue
        for car in batch:
            result = details.get(car.external_id)
            if isinstance(result, ListingExcluded):
                loaded[car.external_id] = _ExcludedDetail(str(result))
            elif result and (result.source, result.external_id) == (car.source, car.external_id):
                loaded[car.external_id] = result
    return loaded


async def _load_detail(
    provider: Provider,
    listing: CarListing,
    semaphore: asyncio.Semaphore,
    *,
    fresh_only: bool = False,
) -> CarListing | _ExcludedDetail | None:
    """Загружает карточку с повтором и сверяет её идентичность перед объединением."""
    if isinstance(provider, BatchDetailProvider):
        return (await _load_group(provider, [listing], semaphore)).get(listing.external_id)
    try:
        for attempt in range(3):
            try:
                async with semaphore, detail_timeout(45):
                    detail = await provider.get_listing(listing.external_id)
                break
            except (
                ProviderUnavailable,
                TimeoutError,
                httpx.NetworkError,
                httpx.TimeoutException,
            ) as exc:
                delay = retry_delay(listing.source, exc, attempt)
                if delay is None:
                    raise
                log.warning(
                    "Повтор загрузки карточки",
                    extra={
                        "event_fields": {
                            "provider": listing.source,
                            "listing_id": listing.external_id,
                            "attempt": attempt + 1,
                            "delay_seconds": delay,
                            "error": type(exc).__name__,
                        },
                    },
                )
                await asyncio.sleep(delay)
        if (detail.source, detail.external_id) != (listing.source, listing.external_id):
            log.warning(
                "Leasing candidate source=%s id=%s url=%s rejected: detail identity mismatch "
                "source=%s id=%s",
                listing.source,
                listing.external_id,
                listing.source_url,
                detail.source,
                detail.external_id,
            )
            return None
        if fresh_only:
            return detail
        merged = merge_listing_data(
            listing.model_dump(mode="json"), detail.model_dump(mode="json"),
        )
        # get_listing возвращает подробную карточку даже без служебной метки выдачи.
        if detail.photos:
            merged["photos"] = list(detail.photos)
        return CarListing.model_validate(merged)
    except ListingExcluded as exc:
        return _ExcludedDetail(str(exc))
    except Exception as exc:
        log.warning(
            "Leasing candidate source=%s id=%s url=%s rejected: detail unavailable error=%s",
            listing.source,
            listing.external_id,
            listing.source_url,
            type(exc).__name__,
        )
        return None


def _analysis_batches(
    details: Sequence[CarListing | None],
    filters: CarSearchFilters,
    vat: Decimal,
    markup: Markup,
) -> Iterator[tuple[list[CarListing], Decimal | None]]:
    """Выдаёт пятёрки источников и минимальную цену ещё не разобранных карточек."""
    unique = {
        (listing.source, listing.external_id): listing
        for listing in details
        if listing is not None and not _excluded_location(listing)
    }

    # Анализ описания не меняет цену объявления и исходные признаки НДС.
    prices = {
        key: final_price(LeasingCandidate(car, listing_vat(car), Decimal(0)), vat, markup)
        for key, car in unique.items()
    }
    sources: dict[str, list[tuple[str, str]]] = {}

    def priority(key: tuple[str, str]) -> tuple[Decimal, bool, tuple[str, str]]:
        """При равной цене сначала проверяет карточки с подтверждёнными параметрами."""
        return prices[key], score_listing(unique[key], filters) is None, key

    for key in sorted(unique, key=priority):
        sources.setdefault(key[0], []).append(key)
    for offset in range(0, max(map(len, sources.values()), default=0), 5):
        keys = [key for group in sources.values() for key in group[offset:offset + 5]]
        keys.sort(key=priority)
        remaining = (
            prices[group[offset + 5]] for group in sources.values() if len(group) > offset + 5
        )
        yield [unique[key] for key in keys], min(remaining, default=None)


FILTER_CRITERIA = (
    "brand",
    "model",
    "generation_code",
    "restyling",
    "modification",
    "trim",
    "city",
    "year_from",
    "year_to",
    "model_year",
    "engine_volume_cm3",
    "nominal_engine_volume_cm3",
    "fuel_type",
    "transmission",
    "drive",
    "body_type",
    "steering_wheel",
    "color",
    "power_hp",
    "vehicle_condition",
    "max_mileage_km",
)


def _rejection_reasons(listing: CarListing, filters: CarSearchFilters) -> list[str]:
    """Сохраняет порядок причин, не дублируя совпавшие ограничения поколения."""
    return list(dict.fromkeys(listing_rejections(listing, filters)))


def _verified_candidate(listing: CarListing, filters: CarSearchFilters) -> LeasingCandidate:
    """Рассчитывает признаки прошедшей фильтры машины только по проверенной версии."""
    if filters.vehicle_condition == "new" and listing.mileage_km is not None:
        listing = listing.model_copy(
            update={"extra": {**listing.extra, "considered_new_by_mileage": True}},
        )
    elif "considered_new_by_mileage" in listing.extra:
        extra = dict(listing.extra)
        extra.pop("considered_new_by_mileage")
        listing = listing.model_copy(update={"extra": extra})
    return LeasingCandidate(listing, listing_vat(listing), preference_score(listing, filters))


def _eligible_candidates(
    details: Sequence[CarListing],
    filters: CarSearchFilters,
    vat: Decimal,
    markup: Markup,
    diagnostics: OfferDiagnostics,
    checked: Sequence[list[str]] | None = None,
) -> list[LeasingCandidate]:
    """Проверяет требования к машине, сохраняя запасные варианты сверх бюджета."""
    candidates = []
    rejected = dict.fromkeys(FILTER_CRITERIA, 0)
    if checked is None:
        checked = [_rejection_reasons(listing, filters) for listing in details]
    for listing, reasons in zip(details, checked, strict=True):
        if _excluded_location(listing):
            diagnostics.observe(listing, reason="Местоположение исключено из подбора.")
            continue
        if reasons:
            diagnostics.observe(
                listing,
                reason=describe_filter_rejection(
                    reasons,
                    listing_city=listing.city,
                    requested_city=filters.city,
                ),
            )
            for reason in reasons:
                if reason in rejected:
                    rejected[reason] += 1
            log.info(
                "Leasing candidate source=%s id=%s url=%s rejected: %s",
                listing.source,
                listing.external_id,
                listing.source_url,
                reasons,
            )
            continue
        item = _verified_candidate(listing, filters)
        listing = item.listing
        evidence_failure = matches_required_evidence(listing, filters)
        if evidence_failure == "interior_color_unconfirmed" and listing.photos:
            log.info(
                "Leasing candidate source=%s id=%s: checking interior from photos",
                listing.source,
                listing.external_id,
            )
        elif evidence_failure:
            diagnostics.observe(listing, reason=describe_interior_rejection(evidence_failure))
            attributes = listing.extra.get("attributes")
            attrs = attributes if isinstance(attributes, dict) else {}
            log.info(
                "Leasing candidate source=%s id=%s rejected: %s "
                "description_present=%s vat_mentioned=%s vat_badge_present=%s interior_present=%s",
                listing.source,
                listing.external_id,
                evidence_failure,
                bool(listing.description_original.strip()),
                "ндс" in listing.description_original.casefold(),
                any("ндс" in str(key).casefold() for key in attrs),
                bool(attrs.get("Цвет салона")),
            )
            continue
        total = final_price(item, vat, markup)
        diagnostics.record_price(listing, total)
        within_budget = filters.budget_rub is None or total <= filters.budget_rub
        log.info(
            "Leasing candidate source=%s id=%s url=%s score=%s price=%s "
            "vat=%s final_price=%s within_budget=%s",
            listing.source,
            listing.external_id,
            listing.source_url,
            item.score,
            listing.price,
            item.vat,
            total,
            within_budget,
        )
        if exceeds_offer_limit(total, filters.budget_rub):
            diagnostics.observe(
                listing, reason="Итоговая цена с НДС и наценкой выше бюджета на 15% или более.",
            )
            continue
        candidates.append(item)
    log.info("Leasing rejection counts by criterion: %s", rejected)
    return candidates


def _outside_publication_period(listing: CarListing, filters: CarSearchFilters) -> bool:
    """Проверяет известную дату публикации по периоду текущей попытки."""
    return listing.published_at is not None and not is_recent_publication(
        listing.published_at,
        filters.search_recent_days or RECENT_DAYS,
    )


@dataclass
class _OfferCards:
    """Хранит карточки и их источники до завершения подбора по одному письму."""

    originals: dict[tuple[str, str], CarListing] = field(default_factory=dict)
    details: dict[tuple[str, str], CarListing] = field(default_factory=dict)
    providers: dict[tuple[str, str], Provider] = field(default_factory=dict)
    examined: set[tuple[str, str, bool]] = field(default_factory=set)
    analyzed: set[tuple[str, str]] = field(default_factory=set)
    attempted: set[tuple[str, str]] = field(default_factory=set)
    load_failed: bool = False

    async def load_batch(
        self,
        results: dict[str, SearchResult],
        batch: list[tuple[Provider, CarListing]],
        diagnostics: OfferDiagnostics,
        *,
        refresh: bool,
    ) -> None:
        """Объединяет новые карточки и обновления из выдачи без повторной загрузки."""
        names = {id(provider): name for name, (provider, _) in results.items()}
        selected: dict[str, list[CarListing]] = {name: [] for name in results}
        for provider, car in batch:
            selected[names[id(provider)]].append(car)
            self.attempted.add((car.source, car.external_id))
        limit = asyncio.Semaphore(3)
        loaded = await asyncio.gather(
            *(
                self.fetch(name, (provider, selected[name]), diagnostics, limit)
                for name, (provider, _) in results.items()
            ),
        )
        batches = dict(zip(results, loaded, strict=True))
        if refresh:
            for name, (_, listings) in results.items():
                batches[name].extend(
                    car for car in listings
                    if car.source == name and car.extra.get("details_fetched_at")
                    and (name, car.external_id) in self.details
                )
        self.merge(results, batches)

    async def fetch(
        self,
        name: str,
        result: SearchResult,
        diagnostics: OfferDiagnostics,
        limit: asyncio.Semaphore,
    ) -> list[CarListing]:
        """Читает уже отобранные карточки в пределах общего лимита параллелизма."""
        provider, listings = result
        if not listings:
            return []
        grouped = (
            await _load_group(provider, listings, limit)
            if isinstance(provider, BatchDetailProvider)
            else None
        )
        local = asyncio.Semaphore(1 if name in {"auto_ru", "avito"} else 2)

        async def fetch_one(listing: CarListing) -> CarListing | None:
            """Использует уже сверенную подробную карточку до финального обновления."""
            if name == "drom" and listing.source == name and listing.extra.get("details_fetched_at"):
                return listing
            if grouped is not None:
                detail = grouped.get(listing.external_id)
            else:
                async with local:
                    detail = await _load_detail(provider, listing, limit)
            if isinstance(detail, _ExcludedDetail):
                diagnostics.observe(listing, reason=detail.reason)
                return None
            if detail is None:
                self.load_failed = True
                diagnostics.observe(listing, reason="Не удалось загрузить и сверить карточку.")
            return detail

        async with detail_batch(provider):
            loaded = await asyncio.gather(*(fetch_one(item) for item in listings))
        return [item for item in loaded if item is not None]

    def _replace(self, detail: CarListing) -> None:
        """Сбрасывает выводы по старой версии, включая причины пропуска при расширении."""
        key = (detail.source, detail.external_id)
        if self.originals.get(key) == detail:
            return
        self.originals[key] = self.details[key] = detail
        self.analyzed.discard(key)
        self.examined.discard((*key, False))
        self.examined.discard((*key, True))

    async def price_snapshot(
        self,
        details: list[CarListing],
        diagnostics: OfferDiagnostics,
    ) -> set[tuple[str, str]]:
        """Обновляет цены и признаки НДС до ранжирования, исключает сбои из сравнения."""
        limit = asyncio.Semaphore(3)
        groups: dict[str, dict[int, list[CarListing]]] = {}
        confirmed: set[tuple[str, str]] = set()
        for car in details:
            key = car.source, car.external_id
            provider = self.providers.get(key)
            if provider is None:
                confirmed.add(key)
            else:
                groups.setdefault(car.source, {}).setdefault(id(provider), []).append(car)

        async def refresh_source(batches: dict[int, list[CarListing]]) -> None:
            """Использует по одному браузерному контексту на источник за раз."""
            for batch in batches.values():
                first = batch[0]
                provider = self.providers[first.source, first.external_id]
                grouped = (
                    await _load_group(provider, batch, limit)
                    if isinstance(provider, BatchDetailProvider)
                    else None
                )
                width = 1 if first.source in {"auto_ru", "avito"} else 2
                async with detail_batch(provider):
                    for start in range(0, len(batch), width):
                        chunk = batch[start:start + width]
                        if grouped is not None:
                            loaded = [grouped.get(car.external_id) for car in chunk]
                        else:
                            loaded = await asyncio.gather(*(
                                _load_detail(provider, car, limit, fresh_only=True) for car in chunk
                            ))
                        for car, fresh in zip(chunk, loaded, strict=True):
                            if isinstance(fresh, _ExcludedDetail):
                                diagnostics.observe(car, reason=fresh.reason)
                                continue
                            if fresh is None:
                                diagnostics.observe(
                                    car, reason="Не удалось повторно загрузить карточку.",
                                )
                                continue
                            self._replace(fresh)
                            confirmed.add((fresh.source, fresh.external_id))

        await asyncio.gather(*(refresh_source(group) for group in groups.values()))
        return confirmed

    def merge(
        self,
        results: dict[str, SearchResult],
        batches: dict[str, list[CarListing]],
    ) -> None:
        """Объединяет источники в порядке настройки независимо от времени ответа."""
        for name, (provider, _) in results.items():
            for detail in batches[name]:
                key = (detail.source, detail.external_id)
                if key in self.details and detail.source != name:
                    continue
                self._replace(detail)
                if detail.source == name:
                    self.providers[key] = provider

    def available(
        self,
        filters: CarSearchFilters,
        diagnostics: OfferDiagnostics,
        excluded_sellers: SellerRules,
    ) -> list[CarListing]:
        """Повторно допускает карточку при расширении периода, пробега или снятии пожеланий."""
        details = []
        for key, detail in self.details.items():
            if (*key, filters.sort_by_price) in self.examined:
                continue
            # Площадки подмешивают другие города. Сохраняем их для поиска по России.
            if filters.city and detail.city and not matches_listing_city(detail, filters.city):
                diagnostics.record_skip(
                    detail,
                    describe_filter_rejection(
                        ["city"], listing_city=detail.city, requested_city=filters.city,
                    ),
                )
                continue
            if is_out_of_stock(detail):
                diagnostics.observe(detail, reason=OUT_OF_STOCK_REASON)
            elif seller_reason := seller_exclusion_reason(detail, excluded_sellers):
                diagnostics.observe(detail, reason=seller_reason)
            elif _outside_publication_period(detail, filters):
                diagnostics.observe(
                    detail,
                    reason="Объявление опубликовано раньше заданного периода.",
                )
            elif not matches_generation(detail, filters):
                diagnostics.observe(detail, reason=describe_filter_rejection(["generation_code"]))
            elif not matches_model_year(detail, filters):
                diagnostics.observe(detail, reason=describe_filter_rejection(["model_year"]))
            elif _outside_production_year(detail, filters):
                diagnostics.record_skip(detail, "Год выпуска не соответствует заявке.")
                continue
            elif (
                detail.mileage_km is not None
                and filters.max_mileage_km is not None
                and detail.mileage_km > filters.max_mileage_km
            ):
                diagnostics.observe(detail, reason=describe_filter_rejection(["max_mileage_km"]))
            else:
                details.append(detail)
        return details

    async def analyze(
        self,
        listing: CarListing,
        filters: CarSearchFilters,
        analyze_detail: Callable[[CarListing], Awaitable[CarListing]],
    ) -> CarListing:
        """Повторно использует разбор описания, сохраняя уточнённые год и пробег."""
        key = (listing.source, listing.external_id)
        if key not in self.analyzed:
            self.details[key] = await analyze_detail(listing)
            self.analyzed.add(key)
        detail = self.details[key]
        if filters.city and not matches_listing_city(detail, filters.city):
            return detail
        if not _outside_production_year(detail, filters) and (
            filters.max_mileage_km is None
            or detail.mileage_km is None
            or detail.mileage_km <= filters.max_mileage_km
        ):
            self.examined.add((*key, filters.sort_by_price))
        return detail
