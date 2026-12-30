"""Подбор автомобиля и подготовка коммерческого предложения по письму."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import Decimal
from functools import partial

from app.core.config import Settings
from app.documents.offer import render_offer
from app.domain.markup import Markup
from app.domain.photo_colors import photo_color_requirements
from app.domain.request_fallbacks import restore_listing_reference, restore_request_color_and_year
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_exclusions import SellerRules
from app.domain.vehicle_request import normalize_search_constraints
from app.llm.engine_lookup import lookup_engine
from app.llm.listing_analysis import StructuredClient, analyze_listing
from app.llm.vehicle_request import (
    EmailSearchRequest,
    extract_request,
    extract_requests,
    offer_client,
)
from app.offers.cards.analysis import eligible_candidates
from app.offers.cards.prioritization import analysis_batches
from app.offers.cards.rules import (
    verified_candidate,
)
from app.offers.contracts import NoPreparedOffer as NoPreparedOffer
from app.offers.contracts import OfferRequest, ReportStage
from app.offers.contracts import PreparedOffer as PreparedOffer
from app.offers.models import OfferCandidate
from app.offers.ports import ListingAnalyzer, OfferAdapters, RequestExtractor
from app.offers.scenarios.evaluate_candidate import evaluate_candidates
from app.offers.scenarios.prepare_document import render_candidate as _render_candidate
from app.offers.scenarios.prepare_offer import OfferSelection, PrepareOffer
from app.offers.scenarios.prepare_selected_offer import prepare_selected
from app.offers.search.contracts import OfferPreparationError, ProviderFactory, SearchResult
from app.offers.search.mileage import NEW_CAR_MAX_MILEAGE_KM, apply_mileage_default
from app.offers.search.supplemental import supplemental_search
from app.offers.selection.ranking import score_listing
from app.providers.model_identity import resolve_catalog_model
from app.providers.registry import get_provider, request_providers
from app.quotes.ports import Cache
from app.services.equipment_reference_cache import save_equipment_reference
from app.services.marketplace_search import provider_names, search_marketplaces
from app.services.modification_review import ModificationCatalog, ModificationReview
from app.services.offer_diagnostics import (
    OfferDiagnostics,
)
from app.services.offer_location import ReadAvitoListing
from app.services.offer_progress import OfferStage, ReportProgress
from app.services.photo.codex_gallery import prepare_reviewed_photos
from app.services.photo.offer import OfferPhotos
from app.services.result_cache import AnalysisCache, read_result, result_key, save_request
from app.services.trim_review import TrimCatalog, TrimReview

log = logging.getLogger(__name__)


def offer_adapters() -> OfferAdapters:
    """Собирает стандартные операции подбора для самостоятельного запуска."""
    return OfferAdapters(
        extract=extract_request,
        provider=get_provider,
        analyze=analyze_listing,
        review=prepare_reviewed_photos,
        render=render_offer,
    )


async def _cached_parameters(
    original: str,
    settings: Settings,
    cache: Cache | None,
) -> tuple[str, CarSearchFilters | None]:
    """Восстанавливает параметры одиночной заявки, добавляя текст только в памяти."""
    key = result_key(
        "mail-parameters-v9",
        settings.codex_text_model + ":" + settings.codex_text_reasoning_effort + ":" + original,
    )
    filters = await read_result(cache, key, CarSearchFilters)
    if filters is None or not filters.brand or not filters.model:
        return key, None
    filters.search_request = original
    normalize_search_constraints(filters)
    return key, filters


async def mail_requests(
    text: EmailSearchRequest,
    settings: Settings,
    cache: Cache | None,
) -> list[CarSearchFilters | None]:
    """Извлекает все позиции без записи фрагментов переписки в кэш."""
    key, cached = await _cached_parameters(text.current().as_text(), settings, cache)
    if cached is not None:
        return [cached]
    try:
        requests = await extract_requests(text, offer_client(settings))
    except (ValueError, RuntimeError, OSError) as exc:
        raise OfferPreparationError("Не удалось извлечь параметры автомобиля из письма.") from exc
    if len(requests) == 1 and requests[0] is not None:
        await save_request(cache, key, requests[0])
    return requests


async def _request_parameters(
    text: str | EmailSearchRequest,
    settings: Settings,
    cache: Cache | None,
    extract: RequestExtractor | None = None,
) -> CarSearchFilters:
    """Получает параметры для вызова подбора ровно одного автомобиля."""
    original = text.current().as_text() if isinstance(text, EmailSearchRequest) else text
    key, cached = await _cached_parameters(original, settings, cache)
    if cached is not None:
        return cached
    filters = await (extract or extract_request)(text, offer_client(settings))
    await save_request(cache, key, filters)
    filters.search_request = original
    return filters


async def _extract_filters(
    text: str | EmailSearchRequest | CarSearchFilters,
    settings: Settings,
    cache: Cache | None = None,
    extract: RequestExtractor | None = None,
) -> CarSearchFilters:
    """Извлекает параметры запроса и подставляет исходные ограничения по году и пробегу."""
    try:
        filters = (
            text
            if isinstance(text, CarSearchFilters)
            else await _request_parameters(text, settings, cache, extract)
        )
    except (ValueError, RuntimeError, OSError) as exc:
        raise OfferPreparationError("Не удалось извлечь параметры автомобиля из письма.") from exc
    filters = restore_listing_reference(filters, NEW_CAR_MAX_MILEAGE_KM)
    filters = apply_mileage_default(resolve_catalog_model(filters))
    filters = restore_request_color_and_year(filters, datetime.now().year)
    log.info(
        "Offer request parsed: brand=%s model=%s modification=%s trim=%s "
        "trim_level=%s year_from=%s year_to=%s",
        filters.brand,
        filters.model,
        filters.modification,
        filters.trim,
        filters.trim_level,
        filters.year_from,
        filters.year_to,
    )
    engine_client = offer_client(settings, web_search=True)
    engine = (
        await lookup_engine(filters, engine_client, cache=cache)
        if cache is not None
        else await lookup_engine(filters, engine_client)
    )
    return filters.with_catalog_engine(engine)


async def _analyze_detail(
    listing: CarListing,
    client: StructuredClient,
    timeout: int,
    limit: asyncio.Semaphore,
    cache: AnalysisCache | None,
    analyze: ListingAnalyzer,
) -> CarListing:
    """Обогащает описание или сохраняет исходную карточку при сбое анализа."""
    if not listing.description_original.strip():
        return listing
    try:
        async with limit:
            result, _ = await asyncio.wait_for(
                analyze(listing, client, cache) if cache else analyze(listing, client),
                timeout=timeout,
            )
        evidence = result.extra.get("codex_listing_evidence")
        log.info(
            "Offer description analysis source=%s id=%s evidence=%s equipment=%s",
            listing.source,
            listing.external_id,
            len(evidence) if isinstance(evidence, dict) else 0,
            len(result.equipment),
        )
        return result
    except Exception as exc:
        log.warning(
            "Offer description analysis failed source=%s id=%s error=%s; using parsed listing",
            listing.source,
            listing.external_id,
            type(exc).__name__,
        )
        return listing


async def _confirmed_trims(
    candidates: list[OfferCandidate],
    trim_review: TrimReview,
    diagnostics: OfferDiagnostics,
) -> list[OfferCandidate]:
    """Оставляет подтверждённые максимальные комплектации для точного подбора."""
    await trim_review.load([item.listing for item in candidates])
    confirmed = [item for item in candidates if trim_review.confirmed(item.listing, diagnostics)]
    log.info(
        "Проверка комплектации: до проверки=%s подтверждено=%s не подтверждено=%s",
        len(candidates),
        len(confirmed),
        len(candidates) - len(confirmed),
    )
    return confirmed


async def _prepare_from_results(
    request: OfferRequest,
    results: dict[str, SearchResult],
    filters: CarSearchFilters,
    trim_review: TrimReview | None,
) -> PreparedOffer | None:
    """Проверяет одну выборку объявлений и готовит предложение по подходящей машине."""
    cards, diagnostics = request.cards, request.diagnostics
    details = cards.available(filters, diagnostics, request.excluded_sellers)
    refreshed: set[tuple[str, str]] = set()
    # После первого КП сначала подтверждаем цену и НДС, до дорогого анализа текста.
    if filters.sort_by_price or request.best_price is not None:
        refreshed = await cards.price_snapshot(details, diagnostics)
        details = [
            car for car in cards.available(filters, diagnostics, request.excluded_sellers)
            if (car.source, car.external_id) in refreshed
        ]
    if request.best_price is not None:
        cheaper = []
        for car in details:
            if request.price(verified_candidate(car, filters)) < request.best_price:
                cheaper.append(car)
            else:
                diagnostics.record_skip(car, "Предварительная цена не ниже готового КП.")
        details = cheaper
        if not details:
            log.info("В партии нет подтверждённых цен ниже готового КП")
    if not details:
        return None
    return await _prepare_details(request, details, filters, trim_review, refreshed, len(results))


async def prepare_selected_offer(
    listing: CarListing,
    settings: Settings,
    vat: Decimal,
    markup: Markup,
    *,
    report_stage: ReportStage,
    excluded_sellers: SellerRules,
    result_cache: Cache | None,
    adapters: OfferAdapters | None = None,
) -> PreparedOffer:
    """Готовит КП по свежей карточке, пропуская поиск и сверку с критериями письма."""
    async def prepare(selected: CarListing) -> PreparedOffer | None:
        """Проверяет выбранную карточку без дополнительных условий поиска."""
        filters = CarSearchFilters()
        request = OfferRequest(
            settings=settings,
            vat=vat,
            markup=markup,
            report_stage=report_stage,
            diagnostics=OfferDiagnostics(),
            excluded_sellers=excluded_sellers,
            result_cache=result_cache,
            modifications=ModificationReview(filters, None),
            adapters=adapters or offer_adapters(),
        )
        return await _prepare_details(request, [selected], filters, None, set(), 1)

    return await prepare_selected(listing, excluded_sellers, prepare)


def _batch_analysis(
    request: OfferRequest,
    filters: CarSearchFilters,
) -> tuple[Callable[[CarListing], Awaitable[CarListing]], AnalysisCache | None]:
    """Создаёт анализатор одной партии с общим лимитом и кэшем галереи."""
    settings, result_cache = request.settings, request.result_cache
    timeout = max(settings.codex_timeout_seconds, 90)
    analysis_client = offer_client(settings.model_copy(update={"codex_timeout_seconds": timeout}))
    analysis_limit = asyncio.Semaphore(3)
    text_cache = gallery_cache = None
    if result_cache:
        text_cache = AnalysisCache(
            result_cache, settings.codex_text_model, settings.codex_text_reasoning_effort,
        )
        gallery_cache = AnalysisCache(
            result_cache, settings.codex_photo_model, settings.codex_photo_reasoning_effort,
        )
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
        return await _analyze_detail(
            listing, analysis_client, timeout + 5, analysis_limit, text_cache, request.adapters.analyze,
        )

    return analyze_detail, gallery_cache


async def _prepare_details(
    request: OfferRequest,
    details: list[CarListing],
    filters: CarSearchFilters,
    trim_review: TrimReview | None,
    refreshed: set[tuple[str, str]],
    provider_count: int,
) -> PreparedOffer | None:
    """Анализирует загруженные карточки, проверяет фото и рассчитывает стоимость КП."""
    cards, diagnostics = request.cards, request.diagnostics
    settings, result_cache = request.settings, request.result_cache
    vat, markup = request.vat, request.markup
    if result_cache is not None:
        await asyncio.gather(
            *(save_equipment_reference(result_cache, listing) for listing in details)
        )
    detail_count = len(details)
    analyze_detail, gallery_cache = _batch_analysis(request, filters)
    candidates: list[OfferCandidate] = []
    colors = photo_color_requirements(filters)
    failure: NoPreparedOffer | None = None
    for shortlist, remaining_price in analysis_batches(details, filters, vat, markup):
        await request.report_stage(OfferStage.ANALYZING_LISTINGS)
        analyzed = await asyncio.gather(
            *(cards.analyze(listing, filters, analyze_detail) for listing in shortlist),
        )
        if result_cache is not None:
            await asyncio.gather(
                *(save_equipment_reference(result_cache, listing) for listing in analyzed)
            )
        reasons = await request.modifications.rejections(analyzed, filters)
        candidates.extend(
            eligible_candidates(analyzed, filters, vat, markup, diagnostics, reasons),
        )
        if trim_review:
            candidates = await _confirmed_trims(candidates, trim_review, diagnostics)
        log.info(
            "Offer search: providers=%s listings=%s details=%s eligible=%s photo_pending=%s",
            provider_count,
            len(cards.details),
            detail_count,
            len(candidates),
            len(candidates) if colors.requested else 0,
        )
        photos = OfferPhotos(settings, filters, gallery_cache, request.adapters.review)
        try:
            offer = await evaluate_candidates(
                request, candidates, filters, analyze_detail, trim_review,
                refreshed, remaining_price, partial(_render_candidate, photos=photos, render=request.adapters.render),
            )
        except NoPreparedOffer as error:
            failure = error
            offer = None
        if offer is not None:
            return offer
    if failure:
        raise failure
    return None


async def _load_trim_review(
    trim_catalog: TrimCatalog | None,
    filters: CarSearchFilters,
) -> TrimReview | None:
    """Получает предварительный ориентир до загрузки объявлений."""
    trim_review = TrimReview(trim_catalog) if filters.trim_level == "maximum" else None
    if trim_review:
        await trim_review.load_request(filters)
        if trim_review.request_benchmark_result:
            log.info(
                "Предварительный ориентир по заявке: %s",
                trim_review.request_benchmark_result.equipment.name,
            )
    return trim_review


async def prepare_offer(
    text: str | EmailSearchRequest | CarSearchFilters,
    settings: Settings,
    vat: Decimal,
    markup: Markup,
    *,
    report_progress: ReportProgress | None = None,
    on_prepared: Callable[[PreparedOffer], None] | None = None,
    diagnostics: OfferDiagnostics | None = None,
    excluded_sellers: SellerRules = SellerRules(),
    trim_catalog: TrimCatalog | None = None,
    result_cache: Cache | None = None,
    provider_factory: ProviderFactory | None = None,
    read_avito: ReadAvitoListing | None = None,
    modification_catalog: ModificationCatalog | None = None,
    adapters: OfferAdapters | None = None,
) -> PreparedOffer | None:
    """Ищет КП в бюджете, сохраняя самое дешёвое готовое КП на случай превышения."""

    async def report_stage(stage: OfferStage) -> None:
        """Передаёт смену этапа работающему воркеру."""
        if report_progress is not None:
            await report_progress(stage, None)

    if not isinstance(text, CarSearchFilters):
        await report_stage(OfferStage.EXTRACTING_REQUEST)
    if diagnostics is None:
        diagnostics = OfferDiagnostics()
    adapters = adapters or offer_adapters()
    filters = await _extract_filters(text, settings, result_cache, adapters.extract)
    trim_review = await _load_trim_review(trim_catalog, filters)
    names = provider_names(settings)
    request = OfferRequest(
        settings=settings,
        vat=vat,
        markup=markup,
        report_stage=report_stage,
        diagnostics=diagnostics,
        excluded_sellers=excluded_sellers,
        result_cache=result_cache,
        modifications=ModificationReview(filters, modification_catalog),
        adapters=adapters,
        read_avito=read_avito,
    )
    provider_factory = request_providers(provider_factory or adapters.provider)
    selection = OfferSelection(request, trim_review, on_prepared, _prepare_from_results)

    async def search(attempt: CarSearchFilters) -> dict[str, SearchResult]:
        """Передаёт площадкам зависимости текущей заявки."""
        return await search_marketplaces(
            names,
            attempt,
            report_progress,
            diagnostics=diagnostics,
            provider_factory=provider_factory,
            codex_timeout=settings.codex_timeout_seconds,
        )

    additional = partial(supplemental_search, report_stage=report_stage, diagnostics=diagnostics)
    return await PrepareOffer(search, additional).execute(filters, selection)
