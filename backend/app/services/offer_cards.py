"""Загрузка подробностей, ранжирование карточек и причины отклонений."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from app.domain.generations import matches_generation
from app.domain.listing_data import is_out_of_stock, merge_listing_data
from app.domain.publication import is_recent_publication
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_exclusions import is_excluded_seller
from app.domain.vehicle_request import matches_model_year
from app.providers.base import (
    Provider,
    ProviderAccessRestricted,
    ProviderRequestRejected,
    ProviderUnavailable,
)
from app.providers.registry import detail_batch
from app.services.leasing_selection import (
    POPULAR_COLOR_PREMIUM_RUB,
    SEARCH_RECENT_DAYS,
    LeasingCandidate,
    color_priority,
    final_price,
    listing_vat,
    matches_required_evidence,
    score_listing,
    use_default_color_priority,
)
from app.services.marketplace_search import (
    OfferPreparationError,
    SearchResult,
)
from app.services.offer_diagnostics import (
    OfferDiagnostics,
    describe_filter_rejection,
    describe_interior_rejection,
)

log = logging.getLogger(__name__)


EXCLUDED_SELLER_REASON = "Организация продавца исключена из подбора."
OUT_OF_STOCK_REASON = "Автомобиль снят с продажи или недоступен из наличия."

_EXCLUDED_LOCATIONS = frozenset(
    {
        "чечня",
        "чеченская республика",
        "чеченская респ",
        "грозный",
        "аргун",
        "гудермес",
        "шали",
        "урус-мартан",
        "курчалой",
        "дагестан",
        "республика дагестан",
        "махачкала",
        "дербент",
        "каспийск",
        "хасавюрт",
        "буйнакск",
        "кизляр",
        "избербаш",
        "дагестанские огни",
        "кизилюрт",
        "южно-сухокумск",
        "донецк",
        "луганск",
        "владикавказ",
    }
)


def _excluded_location(listing: CarListing) -> bool:
    """Проверяет явно указанное местоположение объявления по списку исключений."""
    if not listing.city:
        return False
    parts = (part.strip().casefold().replace("ё", "е") for part in listing.city.split(","))
    return any(re.sub(r"^(?:г\.?\s+|город\s+)", "", part) in _EXCLUDED_LOCATIONS for part in parts)


def prioritize_search_results(
    listings: list[CarListing],
    filters: CarSearchFilters,
) -> list[CarListing]:
    """Ставит полные совпадения первыми, сохраняя неполные карточки для проверки."""
    modification = (
        CarSearchFilters(modification=filters.modification) if filters.modification else None
    )
    use_color = use_default_color_priority(filters)

    def group(listing: CarListing) -> tuple[bool, bool, bool]:
        """Группирует по полноте совпадения, модельному году и модификации."""
        return (
            score_listing(listing, filters) is None,
            not matches_model_year(listing, filters),
            modification is not None and score_listing(listing, modification) is None,
        )

    minima: dict[tuple[bool, bool, bool], Decimal] = {}
    for listing in listings:
        if listing.price > 0:
            key = group(listing)
            minima[key] = min(minima.get(key, listing.price), listing.price)

    def rank(listing: CarListing) -> tuple[bool, bool, bool, bool, int, Decimal]:
        """Ранжирует карточку по полноте, цвету и цене."""
        key = group(listing)
        price = listing.price if listing.price > 0 else Decimal("Infinity")
        within = use_color and price <= minima.get(key, Decimal(0)) + POPULAR_COLOR_PREMIUM_RUB
        return (*key, not within if use_color else False, color_priority(listing, within), price)

    return sorted(listings, key=rank)


def _outside_production_year(listing: CarListing, filters: CarSearchFilters) -> bool:
    """Отсекает известный год вне диапазона, оставляя неполные карточки для уточнения."""
    return listing.year is not None and (
        (filters.year_from is not None and listing.year < filters.year_from)
        or (filters.year_to is not None and listing.year > filters.year_to)
    )


def _prioritize_details(
    results: dict[str, SearchResult],
    filters: CarSearchFilters,
    diagnostics: OfferDiagnostics,
    excluded_sellers: frozenset[str] = frozenset(),
) -> list[tuple[Provider, CarListing]]:
    """Отбирает до 30 объявлений на источник для загрузки подробностей."""
    pending = []
    for provider, listings in results.values():
        selected = 0
        for listing in prioritize_search_results(listings, filters):
            diagnostics.observe(listing)
            if is_excluded_seller(listing, excluded_sellers):
                diagnostics.observe(listing, reason=EXCLUDED_SELLER_REASON)
                continue
            if _excluded_location(listing):
                diagnostics.observe(listing, reason="Местоположение исключено из подбора.")
                continue
            if selected >= 30:
                log.info(
                    "Leasing candidate source=%s id=%s url=%s not examined: "
                    "provider detail limit=30",
                    listing.source,
                    listing.external_id,
                    listing.source_url,
                )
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
            pending.append((provider, listing))
            selected += 1
    return pending


async def _load_detail(
    provider: Provider,
    listing: CarListing,
    semaphore: asyncio.Semaphore,
    *,
    fresh_only: bool = False,
) -> CarListing | None:
    """Загружает карточку с повтором и сверяет её идентичность перед объединением."""
    try:
        for attempt in range(2):
            try:
                async with semaphore:
                    detail = await asyncio.wait_for(
                        provider.get_listing(listing.external_id), timeout=45
                    )
                break
            except (ProviderAccessRestricted, ProviderRequestRejected):
                raise
            except (ProviderUnavailable, TimeoutError) as exc:
                if attempt:
                    raise
                log.warning(
                    "Leasing candidate source=%s id=%s url=%s detail fetch failed: "
                    "error=%s; retrying once",
                    listing.source,
                    listing.external_id,
                    listing.source_url,
                    type(exc).__name__,
                )
                await asyncio.sleep(1)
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
        return CarListing.model_validate(
            merge_listing_data(listing.model_dump(mode="json"), detail.model_dump(mode="json"))
        )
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
    markup: Decimal,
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
    complete = {
        key: filters.sort_by_price or score_listing(car, filters) is not None
        for key, car in unique.items()
    }
    use_color = use_default_color_priority(filters)
    minima: dict[tuple[str, bool], Decimal] = {}

    def priority(key: tuple[str, str]) -> tuple[bool, bool, int, Decimal, str, str]:
        """Сравнивает карточки с учётом цветовой надбавки в оставшейся группе."""
        price = prices[key]
        within = use_color and price <= minima[key[0], complete[key]] + POPULAR_COLOR_PREMIUM_RUB
        return (
            not complete[key],
            not within,
            color_priority(unique[key], within),
            price,
            *key,
        )

    while unique:
        minima.clear()
        if use_color:
            for key in unique:
                group = (key[0], complete[key])
                minima[group] = min(prices[key], minima.get(group, prices[key]))
        counts: dict[str, int] = {}
        batch = []
        for key in sorted(unique, key=priority):
            source = key[0]
            if counts.get(source, 0) < 5:
                batch.append(unique.pop(key))
                counts[source] = counts.get(source, 0) + 1
        floor = min((prices[key] for key in unique), default=None) if filters.sort_by_price else None
        yield batch, floor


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
    """Определяет причины отказа, проверяя каждое запрошенное свойство отдельно."""
    reasons = []
    if listing.demonstration:
        reasons.append("demonstration=True")
    if listing.currency != "RUB":
        reasons.append(f"currency={listing.currency!r} (expected RUB)")
    if listing.price <= 0:
        reasons.append(f"price={listing.price} (must be positive)")
    # Isolate each criterion only when the unconditional checks pass.
    # Otherwise every isolated check would appear to fail for the same reason.
    if reasons:
        return reasons
    if not matches_generation(listing, filters):
        reasons.append("generation_code")
    for key in FILTER_CRITERIA:
        if key == "model_year":
            if not matches_model_year(listing, filters):
                reasons.append(key)
            continue
        if (
            key == "max_mileage_km"
            and listing.mileage_km is None
            and filters.vehicle_condition == "new"
            and listing.extra.get("vehicle_condition") == "new"
        ):
            continue
        if getattr(filters, key) is not None:
            only = filters.model_copy(
                update={
                    name: (getattr(filters, name) if name == key else None)
                    for name in FILTER_CRITERIA
                }
            )
            if score_listing(listing, only) is None:
                reasons.append(key)
    return reasons


def _eligible_candidates(
    details: Sequence[CarListing],
    filters: CarSearchFilters,
    vat: Decimal,
    markup: Decimal,
    diagnostics: OfferDiagnostics,
) -> list[LeasingCandidate]:
    """Проверяет соответствие параметрам и бюджету, учитывает причины отклонений."""
    candidates = []
    rejected = dict.fromkeys(FILTER_CRITERIA, 0)
    for listing in details:
        if _excluded_location(listing):
            diagnostics.observe(listing, reason="Местоположение исключено из подбора.")
            continue
        score = score_listing(listing, filters)
        if score is None:
            reasons = _rejection_reasons(listing, filters)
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
        if filters.vehicle_condition == "new" and listing.mileage_km is not None:
            listing = listing.model_copy(
                update={
                    "extra": {
                        **listing.extra,
                        "considered_new_by_mileage": True,
                    }
                }
            )
        item = LeasingCandidate(listing, listing_vat(listing), score)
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
        within_budget = filters.budget_rub is None or total <= filters.budget_rub
        log.info(
            "Leasing candidate source=%s id=%s url=%s score=%s price=%s "
            "vat=%s final_price=%s eligible=%s",
            listing.source,
            listing.external_id,
            listing.source_url,
            score,
            listing.price,
            item.vat,
            total,
            within_budget and evidence_failure is None,
        )
        if within_budget:
            candidates.append(item)
        else:
            diagnostics.observe(listing, reason="Итоговая цена с НДС и наценкой выше бюджета.")
            log.info(
                "Leasing candidate source=%s id=%s url=%s rejected: final price exceeds budget",
                listing.source,
                listing.external_id,
                listing.source_url,
            )
    log.info("Leasing rejection counts by criterion: %s", rejected)
    return candidates


def _outside_publication_period(listing: CarListing, filters: CarSearchFilters) -> bool:
    """Проверяет известную дату публикации по периоду текущей попытки."""
    return listing.published_at is not None and not is_recent_publication(
        listing.published_at,
        filters.search_recent_days or SEARCH_RECENT_DAYS,
    )


@dataclass
class _OfferCards:
    """Хранит карточки и их источники до завершения подбора по одному письму."""

    details: dict[tuple[str, str], CarListing] = field(default_factory=dict)
    providers: dict[tuple[str, str], Provider] = field(default_factory=dict)
    examined: set[tuple[str, str, bool]] = field(default_factory=set)
    analyzed: set[tuple[str, str]] = field(default_factory=set)
    attempted: bool = False

    async def fetch(
        self,
        name: str,
        result: SearchResult,
        filters: CarSearchFilters,
        diagnostics: OfferDiagnostics,
        excluded_sellers: frozenset[str],
        limit: asyncio.Semaphore,
    ) -> list[CarListing]:
        """Читает источник сразу после выдачи, не занимая слоты ожиданием своей очереди."""
        provider, listings = result
        unseen = [car for car in listings if (car.source, car.external_id) not in self.details]
        pending = _prioritize_details(
            {name: (provider, unseen)}, filters, diagnostics, excluded_sellers,
        )
        self.attempted |= bool(pending)
        local = asyncio.Semaphore(1 if name in {"auto_ru", "avito"} else 2)

        async def fetch_one(listing: CarListing) -> CarListing | None:
            """Использует уже сверенную подробную карточку до финального обновления."""
            if name == "drom" and listing.source == name and listing.extra.get("details_fetched_at"):
                return listing
            async with local:
                detail = await _load_detail(provider, listing, limit)
            if detail is None:
                diagnostics.observe(listing, reason="Не удалось загрузить и сверить карточку.")
            return detail

        async with detail_batch(provider):
            loaded = await asyncio.gather(*(fetch_one(item) for _, item in pending))
        return [item for item in loaded if item is not None]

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
                self.details[key] = detail
                if detail.source == name:
                    self.providers[key] = provider

        if self.attempted and not self.details:
            raise OfferPreparationError(
                "Поиск нашёл объявления, но не удалось загрузить их карточки для подготовки КП."
            )

    def available(
        self,
        filters: CarSearchFilters,
        diagnostics: OfferDiagnostics,
        excluded_sellers: frozenset[str],
    ) -> list[CarListing]:
        """Повторно допускает карточку при расширении периода, пробега или снятии пожеланий."""
        details = []
        for key, detail in self.details.items():
            if (*key, filters.sort_by_price) in self.examined:
                continue
            if is_out_of_stock(detail):
                diagnostics.observe(detail, reason=OUT_OF_STOCK_REASON)
            elif is_excluded_seller(detail, excluded_sellers):
                diagnostics.observe(detail, reason=EXCLUDED_SELLER_REASON)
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
        if not _outside_production_year(detail, filters) and (
            filters.max_mileage_km is None
            or detail.mileage_km is None
            or detail.mileage_km <= filters.max_mileage_km
        ):
            self.examined.add((*key, filters.sort_by_price))
        return detail
