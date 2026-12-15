"""Подбор автомобиля и подготовка коммерческого предложения по письму."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum, auto

import httpx

from app.core.config import Settings, get_settings
from app.documents.offer import proposal_features, render_offer
from app.domain.listing_data import is_out_of_stock, merge_listing_data
from app.domain.mercedes import e_class_search_indexes, g_class_amg_model
from app.domain.photo_colors import photo_color_requirements
from app.domain.publication import is_recent_publication
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_exclusions import is_excluded_seller
from app.domain.taxonomy import color_alternatives, lexus_search_variant
from app.domain.vehicle_request import matches_model_year
from app.llm.engine_lookup import lookup_engine
from app.llm.leasing import EmailSearchRequest, extract_request, leasing_client, photo_client
from app.llm.listing_analysis import StructuredClient, analyze_listing
from app.providers.base import (
    Provider,
    ProviderAccessRestricted,
    ProviderRequestRejected,
    ProviderUnavailable,
    SupplementalSearchProvider,
)
from app.providers.codex_search import CodexSearchError, codex_search_timeout
from app.providers.registry import get_provider
from app.quotes.ports import Cache
from app.services.equipment_reference_cache import save_equipment_reference
from app.services.leasing_selection import (
    POPULAR_COLOR_PREMIUM_RUB,
    LeasingCandidate,
    apply_mileage_default,
    color_priority,
    final_price,
    listing_vat,
    matches_required_evidence,
    score_listing,
    select_candidate,
    use_default_color_priority,
)
from app.services.offer_diagnostics import (
    OfferDiagnostics,
    describe_filter_rejection,
    describe_interior_rejection,
    describe_photo_color_rejection,
)
from app.services.offer_progress import OfferStage, ProviderSearchStatus, ReportProgress
from app.services.photo_review import ReviewedPhotos, prepare_reviewed_photos
from app.services.result_cache import read_result, result_key, save_result
from app.services.trim_review import TrimCatalog, TrimReview

log = logging.getLogger(__name__)
SEARCH_RECENT_DAYS = 14
RUSSIAN_PROVIDERS = frozenset({"auto_ru", "drom", "codex", "avito"})
OPTIONAL_PROVIDERS = frozenset({"avito"})
PROVIDER_ALIASES = {"auto.ru": "auto_ru", "autoru": "auto_ru"}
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


@dataclass(frozen=True)
class PreparedOffer:
    """Готовый документ и ссылка на выбранное объявление."""

    pdf: bytes
    listing_url: str | None


class OfferPreparationError(RuntimeError):
    """Причина сбоя подготовки КП, пригодная для отображения в истории писем."""


class NoPreparedOffer(OfferPreparationError):
    """Обозначает завершённую проверку без карточки, пригодной для КП."""


class CandidatePhotoRejection(Enum):
    """Различает отсутствие обложки и неподтверждённое пожелание по цвету."""

    COVER = auto()
    COLOR = auto()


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


type SearchResult = tuple[Provider, list[CarListing]]
type ReportStage = Callable[[OfferStage], Awaitable[None]]


async def _request_parameters(
    text: str | EmailSearchRequest,
    settings: Settings,
    cache: Cache | None,
) -> CarSearchFilters:
    """Повторно использует успешный разбор письма; исходную переписку на диск не пишет."""
    original = text.as_text() if isinstance(text, EmailSearchRequest) else text
    key = result_key(
        "mail-parameters-v1",
        settings.codex_text_model + ":" + settings.codex_text_reasoning_effort + ":" + original,
    )
    filters = await read_result(cache, key, CarSearchFilters)
    if filters is None or not filters.brand or not filters.model:
        filters = await extract_request(text, leasing_client(settings))
        await save_result(cache, key, filters, exclude={"search_request"})
    filters.search_request = original
    return filters


async def _extract_filters(
    text: str | EmailSearchRequest,
    settings: Settings,
    cache: Cache | None = None,
) -> CarSearchFilters:
    """Извлекает параметры запроса и подставляет исходные ограничения по году и пробегу."""
    try:
        filters = await _request_parameters(text, settings, cache)
    except Exception as exc:
        raise OfferPreparationError("Не удалось извлечь параметры автомобиля из письма.") from exc
    filters = apply_mileage_default(filters)
    if filters.year_from is None and filters.year_to is None and filters.model_year is None:
        filters = filters.model_copy(update={"year_from": datetime.now().year})
    log.info(
        "Leasing request parsed: brand=%s model=%s modification=%s trim=%s "
        "trim_level=%s year_from=%s year_to=%s",
        filters.brand,
        filters.model,
        filters.modification,
        filters.trim,
        filters.trim_level,
        filters.year_from,
        filters.year_to,
    )
    engine_client = leasing_client(settings, web_search=True)
    engine = (
        await lookup_engine(filters, engine_client, cache=cache)
        if cache is not None
        else await lookup_engine(filters, engine_client)
    )
    return filters.with_catalog_engine(engine)


def _marketplace_filters(filters: CarSearchFilters) -> CarSearchFilters:
    """Строит запрос площадки с учётом частично заполненных карточек."""
    lexus_variant = (
        lexus_search_variant(filters.model, filters.modification)
        if filters.brand == "Lexus" and filters.model
        else None
    )
    g_class_amg = (
        g_class_amg_model(filters.model, filters.modification)
        if filters.brand == "Mercedes-Benz" and filters.model
        else None
    )
    return CarSearchFilters(
        brand=filters.brand,
        model=filters.model,
        modification=filters.modification
        if filters.catalog_engine or e_class_search_indexes(filters) or lexus_variant or g_class_amg
        else None,
        city=filters.city,
        restyling=filters.restyling,
        generation_code=filters.generation_code,
        trim_level=filters.trim_level,
        countries=["RU"],
        limit=100,
        sort_by_price=True,
        year_from=filters.year_from,
        year_to=filters.year_to,
        model_year=filters.model_year,
        search_colors=color_alternatives(filters.color),
        search_max_mileage_km=filters.max_mileage_km,
        engine_volume_cm3=filters.engine_volume_cm3,
        nominal_engine_volume_cm3=filters.nominal_engine_volume_cm3,
        power_hp=filters.power_hp,
        fuel_type=filters.fuel_type,
        transmission=filters.transmission,
        drive=filters.drive,
        body_type=filters.body_type,
        steering_wheel=filters.steering_wheel,
        trim=filters.trim,
        preferences=filters.preferences,
        search_request=filters.search_request,
        vat_required=filters.vat_required,
        excluded_interior_colors=filters.excluded_interior_colors,
        interior_colors=filters.interior_colors,
        preferred_body_colors=filters.preferred_body_colors,
        excluded_body_colors=filters.excluded_body_colors,
        search_recent_days=filters.search_recent_days or SEARCH_RECENT_DAYS,
        search_no_damage=True,
        search_in_stock=True,
    ).with_catalog_engine(filters.catalog_engine)


def _provider_names(settings: Settings) -> list[str]:
    """Определяет включённые площадки в порядке отправки запросов."""
    configured = [name.strip().lower() for name in settings.enabled_providers.split(",")]
    names = list(
        dict.fromkeys(
            canonical
            for name in configured
            if (canonical := PROVIDER_ALIASES.get(name, name)) in RUSSIAN_PROVIDERS
        )
    )
    if not names:
        raise OfferPreparationError("Поиск недоступен. Ни одна площадка объявлений не настроена.")
    log.info("Leasing Russian providers: %s", names)
    return names


async def _search_provider(
    name: str,
    filters: CarSearchFilters,
    search_filters: CarSearchFilters,
    *,
    provider: Provider | None = None,
) -> SearchResult:
    """Ищет объявления на одной площадке с повтором временного сбоя."""
    provider = provider or get_provider(name)
    provider_filters = search_filters
    model = (filters.model or "").replace(" ", "")
    badge = re.match(r"^(\d{3})(?=\s|$)", filters.modification or "")
    combined = re.fullmatch(r"([a-zA-Z]{2,})(\d{3})", model)
    if (
        name == "drom"
        and re.fullmatch(r"[a-zA-Z]{2,}", model)
        and badge
        and not (filters.brand == "Lexus" and lexus_search_variant(model, filters.modification))
    ):
        provider_filters = provider_filters.model_copy(update={"model": model + badge[1]})
    elif name == "auto_ru" and combined and filters.brand != "Lexus":
        provider_filters = provider_filters.model_copy(update={"model": combined[1]})
    if name in {"drom", "auto_ru", "codex", "avito"} and (
        filters.year_from is not None or filters.year_to is not None
    ):
        provider_filters = provider_filters.model_copy(
            update={
                "year_from": filters.year_from,
                "year_to": filters.year_to,
            }
        )
    logged_fields = {
        "brand",
        "model",
        "city",
        "restyling",
        "modification",
        "trim",
        "year_from",
        "year_to",
        "engine_volume_cm3",
        "power_hp",
        "fuel_type",
        "transmission",
        "drive",
        "body_type",
        "steering_wheel",
        "search_colors",
        "search_max_mileage_km",
        "search_recent_days",
        "search_no_damage",
        "search_in_stock",
        "vehicle_condition",
        "sort_by_price",
        "countries",
    }
    log.info(
        "Leasing search filters provider=%s filters=%s",
        name,
        provider_filters.model_dump(mode="json", include=logged_fields, exclude_none=True),
    )
    variants = max(1, len(e_class_search_indexes(provider_filters)))
    timeout = (
        codex_search_timeout(get_settings().codex_timeout_seconds, variants=variants)
        if name == "codex"
        else 180 * variants
        if name == "avito"
        else 130 * variants
    )
    first_codex_error: CodexSearchError | None = None
    for attempt in range(2):
        try:
            found = await asyncio.wait_for(provider.search(provider_filters), timeout=timeout)
            break
        except (ProviderUnavailable, TimeoutError) as exc:
            if isinstance(exc, (ProviderAccessRestricted, ProviderRequestRejected)):
                raise
            if attempt:
                if first_codex_error is not None and isinstance(exc, CodexSearchError):
                    raise CodexSearchError(
                        f"Первая попытка. {first_codex_error}\nПовторная попытка. {exc}",
                    ) from exc
                raise
            if isinstance(exc, CodexSearchError):
                first_codex_error = exc
            log.warning("Leasing provider %s failed temporarily; retrying search once", name)
            await asyncio.sleep(1)
    if name == "drom" and provider_filters.model != search_filters.model:
        alternate = provider_filters.model_copy(update={"model": search_filters.model})
        try:
            more = await asyncio.wait_for(provider.search(alternate), timeout=130)
            seen = {(item.source, item.external_id) for item in found}
            found.extend(item for item in more if (item.source, item.external_id) not in seen)
        except Exception:
            if not found:
                raise
            log.warning("Additional model search failed for %s", name)
    return provider, found


async def _search_marketplaces(
    names: list[str],
    filters: CarSearchFilters,
    report_progress: ReportProgress | None,
    *,
    diagnostics: OfferDiagnostics | None = None,
    providers: Mapping[str, Provider] | None = None,
) -> dict[str, SearchResult]:
    """Дожидается всех площадок и последовательно записывает их прогресс."""
    search_filters = _marketplace_filters(filters)
    if diagnostics is not None:
        diagnostics.record_search(search_filters)
    log.info(
        "Leasing marketplace filters: recent_days=%s no_damage=%s in_stock=%s; "
        "listings filtered by the marketplace are not individually visible",
        search_filters.search_recent_days,
        search_filters.search_no_damage,
        search_filters.search_in_stock,
    )
    states = dict.fromkeys(names, ProviderSearchStatus.SEARCHING)
    progress_lock = asyncio.Lock()
    if report_progress is not None:
        await report_progress(OfferStage.SEARCHING, states.copy())

    async def search_with_progress(name: str) -> SearchResult | Exception:
        """Выполняет поиск и обновляет статус одной площадки."""
        try:
            provider = (providers or {}).get(name)
            if provider is None:
                result: SearchResult | Exception = await _search_provider(
                    name, filters, search_filters
                )
            else:
                result = await _search_provider(
                    name,
                    filters,
                    search_filters,
                    provider=provider,
                )
        except Exception as exc:
            result = exc
        if report_progress is not None:
            # The search tasks share the progress reporter's database session.
            async with progress_lock:
                states[name] = (
                    ProviderSearchStatus.FAILED
                    if isinstance(result, Exception)
                    else ProviderSearchStatus.DONE
                )
                await report_progress(OfferStage.SEARCHING, states.copy())
        return result

    search_tasks = [asyncio.create_task(search_with_progress(name)) for name in names]
    await asyncio.gather(*search_tasks, return_exceptions=True)
    results = [task.result() for task in search_tasks]
    successful = {
        name for name, result in zip(names, results, strict=True) if isinstance(result, tuple)
    }
    failed_sources = []
    for name, result in zip(names, results, strict=True):
        if isinstance(result, BaseException):
            log.warning(
                "Leasing provider %s failed: reason=%s exceptions=%s",
                name,
                _provider_failure_reason(result),
                _exception_types(result),
            )
            if name in OPTIONAL_PROVIDERS and successful:
                continue
            if isinstance(result, CodexSearchError):
                failed_sources.append(str(result))
                continue
            source = {
                "auto_ru": "Auto.ru",
                "drom": "Дром",
                "codex": "Codex",
                "avito": "Авито",
            }.get(name, name)
            if isinstance(result, ProviderAccessRestricted):
                reason = "площадка ограничила доступ"
            elif isinstance(result, (TimeoutError, httpx.TimeoutException)) or isinstance(
                result.__cause__, (TimeoutError, httpx.TimeoutException)
            ):
                reason = "площадка не ответила вовремя"
            elif isinstance(result, ProviderRequestRejected):
                reason = "площадка отклонила запрос"
                if result.status_code is not None:
                    reason += f" (HTTP {result.status_code})"
            else:
                reason = "ошибка поиска на площадке"
            failed_sources.append(f"{source} — {reason}")
        else:
            log.info("Leasing provider %s returned %s listings", name, len(result[1]))
    if failed_sources:
        raise OfferPreparationError(
            "\n".join((*failed_sources, "Сравнить цены и подготовить КП не получилось.")),
        )
    return {
        name: result
        for name, result in zip(names, results, strict=True)
        if isinstance(result, tuple)
    }


def _provider_failure_reason(error: BaseException) -> str:
    """Возвращает безопасную категорию отказа без текста исключения и данных запроса."""
    if isinstance(error, ProviderAccessRestricted):
        return "access_restricted"
    if isinstance(error, ProviderRequestRejected):
        return f"request_rejected_http_{error.status_code or 'unknown'}"
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(error, ProviderUnavailable):
        message = str(error)
        if message.startswith(
            ("Не удалось разобрать страницу", "Не удалось загрузить или разобрать")
        ):
            return "load_or_parse_failed"
        if ": ошибка браузера (" in message or ": ошибка Selenium (" in message:
            return "browser_failed"
        if "превышает допустимый размер" in message:
            return "html_too_large"
        if "не удалось определить HTTP-статус" in message:
            return "http_status_unknown"
        if "недоступен (HTTP " in message:
            return "http_unavailable"
        return "provider_unavailable"
    return "unexpected_error"


def _exception_types(error: BaseException) -> str:
    """Возвращает типы цепочки причин без потенциально закрытых сообщений."""
    types: list[str] = []
    current: BaseException | None = error
    while current is not None and len(types) < 5:
        types.append(type(current).__name__)
        current = current.__cause__
    return " -> ".join(types)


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
            if listing.year is not None and (
                (filters.year_from is not None and listing.year < filters.year_from)
                or (filters.year_to is not None and listing.year > filters.year_to)
            ):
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


def _analysis_shortlist(
    details: Sequence[CarListing | None],
    filters: CarSearchFilters,
    vat: Decimal,
    markup: Decimal,
) -> list[CarListing]:
    """Отбирает до пяти карточек на площадку с учётом совпадения, цвета и итоговой цены."""
    unique = {
        (listing.source, listing.external_id): listing
        for listing in details
        if listing is not None and not _excluded_location(listing)
    }

    analysis_minima: dict[tuple[str, bool], Decimal] = {}
    for listing in unique.values():
        complete = score_listing(listing, filters) is not None
        price = final_price(
            LeasingCandidate(listing, listing_vat(listing), Decimal(0)), vat, markup
        )
        key = (listing.source, complete)
        analysis_minima[key] = min(analysis_minima.get(key, price), price)

    def analysis_priority(listing: CarListing) -> tuple[bool, bool, int, Decimal, str, str]:
        """Сравнивает объявления внутри группы полноты и источника."""
        complete = score_listing(listing, filters) is not None
        candidate = LeasingCandidate(listing, listing_vat(listing), Decimal(0))
        price = final_price(candidate, vat, markup)
        use_color = use_default_color_priority(filters)
        within = (
            use_color
            and price <= analysis_minima[(listing.source, complete)] + POPULAR_COLOR_PREMIUM_RUB
        )
        return (
            not complete,
            not within if use_color else False,
            color_priority(listing, within),
            price,
            listing.source,
            listing.external_id,
        )

    ranked = sorted(unique.values(), key=analysis_priority)
    counts: dict[str, int] = {}
    shortlist = []
    skipped = []
    for listing in ranked:
        if counts.get(listing.source, 0) < 5:
            shortlist.append(listing)
            counts[listing.source] = counts.get(listing.source, 0) + 1
        else:
            skipped.append(listing)
    for listing in skipped:
        log.info(
            "Leasing candidate source=%s id=%s url=%s skipped in current batch: "
            "description analysis limit=5 per source",
            listing.source,
            listing.external_id,
            listing.source_url,
        )
    log.info(
        "Leasing shortlist: candidates=%s selected=%s (max 5 per source)",
        len(unique),
        len(shortlist),
    )
    return shortlist


async def _analyze_detail(
    listing: CarListing,
    client: StructuredClient,
    timeout: int,
    limit: asyncio.Semaphore,
) -> CarListing:
    """Обогащает описание или сохраняет исходную карточку при сбое анализа."""
    if not listing.description_original.strip():
        return listing
    try:
        async with limit:
            result, _ = await asyncio.wait_for(
                analyze_listing(listing, client),
                timeout=timeout,
            )
        evidence = result.extra.get("codex_listing_evidence")
        log.info(
            "Leasing description analysis source=%s id=%s evidence=%s equipment=%s",
            listing.source,
            listing.external_id,
            len(evidence) if isinstance(evidence, dict) else 0,
            len(result.equipment),
        )
        return result
    except Exception as exc:
        log.warning(
            "Leasing description analysis failed source=%s id=%s error=%s; using parsed listing",
            listing.source,
            listing.external_id,
            type(exc).__name__,
        )
        return listing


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


async def _render_candidate(
    chosen: LeasingCandidate,
    total: Decimal,
    filters: CarSearchFilters,
    settings: Settings,
    report_stage: ReportStage,
    diagnostics: OfferDiagnostics,
) -> PreparedOffer | CandidatePhotoRejection:
    """Проверяет пожелания по цветам и обложку по фотографиям до формирования PDF."""
    await report_stage(OfferStage.PREPARING_PHOTOS)
    colors = photo_color_requirements(filters)
    try:
        client = photo_client(settings)
        if colors.requested:
            selected_photos = await prepare_reviewed_photos(
                chosen.listing.photos,
                client,
                colors=colors,
            )
        else:
            selected_photos = await prepare_reviewed_photos(chosen.listing.photos, client)
    except Exception as exc:
        diagnostics.observe(chosen.listing, reason="Не удалось обработать фотографии.")
        log.warning(
            "Leasing candidate source=%s id=%s url=%s photo processing failed error=%s",
            chosen.listing.source,
            chosen.listing.external_id,
            chosen.listing.source_url,
            type(exc).__name__,
        )
        raise OfferPreparationError("Не удалось обработать фотографии автомобиля.") from exc
    if colors.requested:
        body = (
            selected_photos.verified_body_color
            if isinstance(selected_photos, ReviewedPhotos)
            else None
        )
        interior = (
            selected_photos.verified_interior_color
            if isinstance(selected_photos, ReviewedPhotos)
            else None
        )
        reason = describe_photo_color_rejection(colors, body, interior)
        log.info(
            "Leasing photo colors source=%s id=%s body=%s interior=%s accepted=%s",
            chosen.listing.source,
            chosen.listing.external_id,
            body,
            interior,
            reason is None,
        )
        if reason:
            diagnostics.observe(chosen.listing, reason=reason)
            return CandidatePhotoRejection.COLOR
    log.info(
        "Leasing proposal photos: source=%s available=%s of %s",
        chosen.listing.source,
        sum(photo is not None for photo in selected_photos),
        len(selected_photos),
    )
    if not selected_photos or not selected_photos[0]:
        diagnostics.observe(chosen.listing, reason="Нет проверенного основного фото для КП.")
        photo_diagnostics = (
            selected_photos.diagnostics if isinstance(selected_photos, ReviewedPhotos) else {}
        )
        log.warning(
            "Leasing candidate source=%s id=%s url=%s rejected: "
            "no verified front photo; photo_diagnostics=%s",
            chosen.listing.source,
            chosen.listing.external_id,
            chosen.listing.source_url,
            photo_diagnostics,
        )
        return CandidatePhotoRejection.COVER
    await report_stage(OfferStage.CREATING_PDF)
    try:
        pdf = await asyncio.to_thread(render_offer, chosen, total, selected_photos)
    except Exception as exc:
        diagnostics.observe(chosen.listing, reason="Не удалось сформировать PDF для карточки.")
        raise OfferPreparationError(
            "Не удалось сформировать PDF коммерческого предложения."
        ) from exc
    return PreparedOffer(pdf=pdf, listing_url=chosen.listing.source_url or None)


async def _refresh_candidate(
    provider: Provider,
    listing: CarListing,
    filters: CarSearchFilters,
    semaphore: asyncio.Semaphore,
    analyze_detail: Callable[[CarListing], Awaitable[CarListing]],
    diagnostics: OfferDiagnostics,
    excluded_sellers: frozenset[str],
) -> LeasingCandidate | None:
    """Перепроверяет параметры объявления и сохраняет причины отсева."""
    # При исчезновении обозначения версии старые данные не должны подтверждать максимум.
    fresh = await _load_detail(
        provider,
        listing,
        semaphore,
        fresh_only=filters.trim_level == "maximum",
    )
    if fresh is None:
        diagnostics.observe(listing, reason="Не удалось повторно загрузить карточку.")
        return None
    if is_out_of_stock(fresh):
        diagnostics.observe(fresh, reason=OUT_OF_STOCK_REASON)
        return None
    if _drom_publication_is_too_old(fresh, filters):
        diagnostics.observe(fresh, reason="Объявление опубликовано раньше заданного периода.")
        return None
    if is_excluded_seller(fresh, excluded_sellers):
        diagnostics.observe(fresh, reason=EXCLUDED_SELLER_REASON)
        return None
    fresh = await analyze_detail(fresh)
    if _excluded_location(fresh):
        diagnostics.observe(fresh, reason="Местоположение исключено из подбора.")
        return None
    score = score_listing(fresh, filters)
    if score is None:
        diagnostics.observe(
            fresh, reason=describe_filter_rejection(_rejection_reasons(fresh, filters))
        )
        return None
    refusal = matches_required_evidence(fresh, filters)
    if refusal and (refusal != "interior_color_unconfirmed" or not fresh.photos):
        diagnostics.observe(fresh, reason=describe_interior_rejection(refusal))
        return None
    return LeasingCandidate(fresh, listing_vat(fresh), score)


def _drom_publication_is_too_old(listing: CarListing, filters: CarSearchFilters) -> bool:
    """Проверяет исходную дату карточки Дрома при подборе по модельному году."""
    return (
        listing.source == "drom"
        and filters.model_year is not None
        and listing.published_at is not None
        and not is_recent_publication(
            listing.published_at, filters.search_recent_days or SEARCH_RECENT_DAYS
        )
    )


async def _select_offer(
    candidates: list[LeasingCandidate],
    providers_by_source: dict[str, Provider],
    filters: CarSearchFilters,
    vat: Decimal,
    markup: Decimal,
    settings: Settings,
    analyze_detail: Callable[[CarListing], Awaitable[CarListing]],
    report_stage: ReportStage,
    diagnostics: OfferDiagnostics,
    excluded_sellers: frozenset[str],
    trim_review: TrimReview | None,
) -> PreparedOffer | None:
    """Перепроверяет выбранную карточку и ищет следующую при отсутствии оснащения или обложки."""
    had_confirmed_candidate = False
    needs_color_check = photo_color_requirements(filters).requested
    missing_equipment = False
    refreshed: set[tuple[str, str]] = set()
    detail_limit = asyncio.Semaphore(1)
    while candidates:
        confirmed = [
            item for item in candidates if not matches_required_evidence(item.listing, filters)
        ]
        chosen = select_candidate(
            confirmed or candidates,
            vat_rate=vat,
            markup=markup,
            prefer_default_colors=use_default_color_priority(filters),
        )
        if chosen is None:
            break
        if trim_review is None:
            had_confirmed_candidate |= bool(confirmed) and not needs_color_check
        identity = (chosen.listing.source, chosen.listing.external_id)
        provider = providers_by_source.get(chosen.listing.source)
        if identity not in refreshed and provider is not None:
            refreshed.add(identity)
            updated = await _refresh_candidate(
                provider,
                chosen.listing,
                filters,
                detail_limit,
                analyze_detail,
                diagnostics,
                excluded_sellers,
            )
            candidates.remove(chosen)
            if updated is not None:
                if (
                    filters.budget_rub is None
                    or final_price(updated, vat, markup) <= filters.budget_rub
                ):
                    candidates.append(updated)
                else:
                    diagnostics.observe(
                        updated.listing, reason="После обновления цена превысила бюджет."
                    )
            continue
        if trim_review:
            await trim_review.load([chosen.listing])
            if not trim_review.confirmed(chosen.listing, diagnostics):
                candidates.remove(chosen)
                continue
            had_confirmed_candidate |= bool(confirmed) and not needs_color_check
        log.info(
            "Leasing selected source=%s id=%s score=%s final_price=%s",
            chosen.listing.source,
            chosen.listing.external_id,
            chosen.score,
            final_price(chosen, vat, markup),
        )
        if not proposal_features(chosen.listing):
            diagnostics.observe(
                chosen.listing,
                reason="Нет подтверждённых сведений об оснащении для КП.",
            )
            log.warning(
                "Leasing candidate source=%s id=%s url=%s cannot prepare offer: "
                "equipment list unavailable",
                chosen.listing.source,
                chosen.listing.external_id,
                chosen.listing.source_url,
            )
            missing_equipment = True
            had_confirmed_candidate |= bool(confirmed)
            candidates.remove(chosen)
            continue
        offer = await _render_candidate(
            chosen,
            final_price(chosen, vat, markup),
            filters,
            settings,
            report_stage,
            diagnostics,
        )
        if isinstance(offer, PreparedOffer):
            return offer
        had_confirmed_candidate |= offer == CandidatePhotoRejection.COVER
        candidates.remove(chosen)
        if candidates:
            await report_stage(OfferStage.ANALYZING_LISTINGS)
    if had_confirmed_candidate:
        if missing_equipment:
            raise NoPreparedOffer("Не удалось получить оснащение подходящих автомобилей.")
        raise NoPreparedOffer("Не найдено подходящее объявление с проверенным основным фото.")
    return None


async def _prepare_from_results(
    results: dict[str, SearchResult],
    filters: CarSearchFilters,
    settings: Settings,
    vat: Decimal,
    markup: Decimal,
    report_stage: ReportStage,
    diagnostics: OfferDiagnostics,
    excluded_sellers: frozenset[str],
    trim_review: TrimReview | None,
    result_cache: Cache | None = None,
) -> PreparedOffer | None:
    """Проверяет одну выборку объявлений и готовит предложение по подходящей машине."""
    await report_stage(OfferStage.LOADING_LISTINGS)
    pending = _prioritize_details(results, filters, diagnostics, excluded_sellers)
    detail_limit = asyncio.Semaphore(3)
    loaded = await asyncio.gather(
        *(_load_detail(provider, listing, detail_limit) for provider, listing in pending)
    )
    details: list[CarListing] = []
    for (_, listing), detail in zip(pending, loaded, strict=True):
        if detail is None:
            diagnostics.observe(listing, reason="Не удалось загрузить и сверить карточку.")
        elif is_out_of_stock(detail):
            diagnostics.observe(detail, reason=OUT_OF_STOCK_REASON)
        elif _drom_publication_is_too_old(detail, filters):
            diagnostics.observe(detail, reason="Объявление опубликовано раньше заданного периода.")
        elif is_excluded_seller(detail, excluded_sellers):
            diagnostics.observe(detail, reason=EXCLUDED_SELLER_REASON)
        elif not matches_model_year(detail, filters):
            diagnostics.observe(detail, reason=describe_filter_rejection(["model_year"]))
        else:
            details.append(detail)
    if pending and not any(detail is not None for detail in loaded):
        raise OfferPreparationError(
            "Поиск нашёл объявления, но не удалось загрузить их карточки для подготовки КП."
        )
    if result_cache is not None:
        await asyncio.gather(
            *(save_equipment_reference(result_cache, listing) for listing in details)
        )
    await report_stage(OfferStage.ANALYZING_LISTINGS)
    detail_count = len(details)
    shortlist = _analysis_shortlist(details, filters, vat, markup)
    timeout = max(settings.codex_timeout_seconds, 90)
    analysis_client = leasing_client(settings.model_copy(update={"codex_timeout_seconds": timeout}))
    analysis_limit = asyncio.Semaphore(3)
    generation = CarSearchFilters(
        generation_code=filters.generation_code,
        restyling=filters.restyling,
    )

    async def analyze_detail(listing: CarListing) -> CarListing:
        """Анализирует карточку с общим для запроса лимитом параллелизма."""
        # Анализ текста не меняет заводской индекс и рестайлинг из карточки площадки.
        if (generation.generation_code or generation.restyling) and score_listing(
            listing, generation
        ) is None:
            return listing
        return await _analyze_detail(listing, analysis_client, timeout + 5, analysis_limit)

    remaining = details
    colors = photo_color_requirements(filters)
    check_batches = colors.requested or trim_review is not None or filters.model_year is not None
    while shortlist:
        analyzed = await asyncio.gather(*(analyze_detail(listing) for listing in shortlist))
        if result_cache is not None:
            await asyncio.gather(
                *(save_equipment_reference(result_cache, listing) for listing in analyzed)
            )
        candidates = _eligible_candidates(analyzed, filters, vat, markup, diagnostics)
        if trim_review:
            before_trim = len(candidates)
            await trim_review.load([item.listing for item in candidates])
            candidates = [
                item for item in candidates if trim_review.confirmed(item.listing, diagnostics)
            ]
            log.info(
                "Проверка комплектации: до проверки=%s подтверждено=%s не подтверждено=%s",
                before_trim,
                len(candidates),
                before_trim - len(candidates),
            )
        log.info(
            "Leasing search: providers=%s listings=%s details=%s eligible=%s photo_pending=%s",
            len(results),
            len(pending),
            detail_count,
            len(candidates),
            len(candidates) if colors.requested else 0,
        )
        examined = {(listing.source, listing.external_id) for listing in shortlist}
        remaining = [
            listing
            for listing in remaining
            if (listing.source, listing.external_id) not in examined
        ]
        try:
            offer = await _select_offer(
                candidates,
                {name: result[0] for name, result in results.items()},
                filters,
                vat,
                markup,
                settings,
                analyze_detail,
                report_stage,
                diagnostics,
                excluded_sellers,
                trim_review,
            )
        except NoPreparedOffer:
            if not check_batches or not remaining:
                raise
            offer = None
        if offer is not None or not check_batches:
            return offer
        if remaining:
            await report_stage(OfferStage.ANALYZING_LISTINGS)
        shortlist = _analysis_shortlist(remaining, filters, vat, markup)
    return None


async def prepare_offer(
    text: str | EmailSearchRequest,
    settings: Settings,
    vat: Decimal,
    markup: Decimal,
    *,
    report_progress: ReportProgress | None = None,
    diagnostics: OfferDiagnostics | None = None,
    excluded_sellers: frozenset[str] = frozenset(),
    trim_catalog: TrimCatalog | None = None,
    result_cache: Cache | None = None,
    providers: Mapping[str, Provider] | None = None,
) -> PreparedOffer | None:
    """Готовит КП по исходной выборке или дополнительно ищет салон нужного цвета."""

    async def report_stage(stage: OfferStage) -> None:
        """Передаёт смену этапа работающему воркеру."""
        if report_progress is not None:
            await report_progress(stage, None)

    await report_stage(OfferStage.EXTRACTING_REQUEST)
    if diagnostics is None:
        diagnostics = OfferDiagnostics()
    filters = (
        await _extract_filters(text, settings, result_cache)
        if result_cache is not None
        else await _extract_filters(text, settings)
    )
    trim_review = TrimReview(trim_catalog) if filters.trim_level == "maximum" else None
    if trim_review:
        await trim_review.load_request(filters)
        if trim_review.request_benchmark_result:
            log.info(
                "Предварительный ориентир по заявке: %s",
                trim_review.request_benchmark_result.equipment.name,
            )
    results = await _search_marketplaces(
        _provider_names(settings),
        filters,
        report_progress,
        diagnostics=diagnostics,
        providers=providers,
    )
    offer = await _prepare_from_results(
        results,
        filters,
        settings,
        vat,
        markup,
        report_stage,
        diagnostics,
        excluded_sellers,
        trim_review,
        result_cache,
    )
    if (
        offer is not None
        or "codex" not in results
        or not photo_color_requirements(filters).interior.requested
    ):
        return offer
    provider, _ = results["codex"]
    if not isinstance(provider, SupplementalSearchProvider):
        return None

    await report_stage(OfferStage.SEARCHING)
    supplemental_filters = _marketplace_filters(filters)
    try:
        new_listings = await provider.search_additional(supplemental_filters)
    except ProviderUnavailable as error:
        log.warning("Leasing supplemental search unavailable: %s", _exception_types(error))
        return None
    if not new_listings:
        return None
    return await _prepare_from_results(
        {"codex": (provider, new_listings)},
        filters,
        settings,
        vat,
        markup,
        report_stage,
        diagnostics,
        excluded_sellers,
        trim_review,
        result_cache,
    )
