"""Подбор автомобиля и подготовка коммерческого предложения по письму."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from enum import Enum, auto
from time import monotonic

from app.core.config import Settings
from app.documents.offer import display_vehicle, proposal_features, render_offer
from app.domain.errors import ListingExcluded
from app.domain.listing_data import is_out_of_stock
from app.domain.markup import Markup
from app.domain.offer_calculation import OfferCalculation, calculate_offer, exceeds_offer_limit
from app.domain.photo_colors import PaintFinish, photo_color_requirements
from app.domain.request_fallbacks import restore_listing_reference, restore_request_color_and_year
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_exclusions import SellerRules
from app.domain.seller_type import SellerType, seller_type
from app.domain.vehicle_request import normalize_search_constraints
from app.llm.engine_lookup import lookup_engine
from app.llm.leasing import (
    EmailSearchRequest,
    extract_request,
    extract_requests,
    leasing_client,
    photo_client,
)
from app.llm.listing_analysis import StructuredClient, analyze_listing
from app.providers.base import (
    Provider,
    ProviderUnavailable,
    SupplementalSearchProvider,
)
from app.providers.model_identity import resolve_catalog_model
from app.providers.registry import get_provider, request_providers
from app.quotes.ports import Cache
from app.services.equipment_reference_cache import save_equipment_reference
from app.services.leasing_selection import (
    NEW_CAR_MAX_MILEAGE_KM,
    LeasingCandidate,
    apply_mileage_default,
    final_price,
    matches_required_evidence,
    offer_search_attempts,
    score_listing,
    select_candidate,
)
from app.services.marketplace_search import (
    OfferPreparationError,
    ProviderFactory,
    SearchResult,
    _exception_types,
    _marketplace_filters,
    _provider_failure_reason,
    _provider_names,
    _search_marketplaces,
)
from app.services.modification_review import ModificationCatalog, ModificationReview
from app.services.offer_cards import (
    OUT_OF_STOCK_REASON,
    _analysis_batches,
    _detail_batches,
    _eligible_candidates,
    _excluded_location,
    _ExcludedDetail,
    _load_detail,
    _OfferCards,
    _outside_publication_period,
    _prioritize_details,
    _rejection_reasons,
    _verified_candidate,
    seller_exclusion_reason,
)
from app.services.offer_diagnostics import (
    OfferDiagnostics,
    describe_filter_rejection,
    describe_interior_rejection,
    describe_photo_color_rejection,
)
from app.services.offer_location import ReadAvitoListing, confirm_offer_location
from app.services.offer_progress import OfferStage, ReportProgress
from app.services.photo.codex_gallery import prepare_reviewed_photos
from app.services.photo_review import ReviewedPhotos
from app.services.photo_review import prepare_reviewed_photos as prepare_hybrid_photos
from app.services.result_cache import AnalysisCache, read_result, result_key, save_request
from app.services.trim_review import TrimCatalog, TrimReview

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreparedOffer:
    """Готовый документ с источником и данными об автомобиле и цене для отчёта."""

    pdf: bytes
    listing_url: str | None
    vehicle: str | None = field(default=None, compare=False)
    price_rub: Decimal | None = field(default=None, compare=False)
    listing_price_rub: Decimal | None = field(default=None, compare=False)
    listing_city: str | None = field(default=None, compare=False)
    seller_type: SellerType | None = field(default=None, compare=False)
    calculation: OfferCalculation | None = field(default=None, compare=False)


class NoPreparedOffer(OfferPreparationError):
    """Обозначает завершённую проверку без карточки, пригодной для КП."""


class CandidatePhotoRejection(Enum):
    """Различает отсутствие обложки и неподтверждённое пожелание по цвету."""

    PDF = auto()
    COVER = auto()
    COLOR = auto()


type ReportStage = Callable[[OfferStage], Awaitable[None]]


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
        requests = await extract_requests(text, leasing_client(settings))
    except (ValueError, RuntimeError, OSError) as exc:
        raise OfferPreparationError("Не удалось извлечь параметры автомобиля из письма.") from exc
    if len(requests) == 1 and requests[0] is not None:
        await save_request(cache, key, requests[0])
    return requests


async def _request_parameters(
    text: str | EmailSearchRequest,
    settings: Settings,
    cache: Cache | None,
) -> CarSearchFilters:
    """Получает параметры для вызова подбора ровно одного автомобиля."""
    original = text.current().as_text() if isinstance(text, EmailSearchRequest) else text
    key, cached = await _cached_parameters(original, settings, cache)
    if cached is not None:
        return cached
    filters = await extract_request(text, leasing_client(settings))
    await save_request(cache, key, filters)
    filters.search_request = original
    return filters


async def _extract_filters(
    text: str | EmailSearchRequest | CarSearchFilters,
    settings: Settings,
    cache: Cache | None = None,
) -> CarSearchFilters:
    """Извлекает параметры запроса и подставляет исходные ограничения по году и пробегу."""
    try:
        filters = (
            text
            if isinstance(text, CarSearchFilters)
            else await _request_parameters(text, settings, cache)
        )
    except (ValueError, RuntimeError, OSError) as exc:
        raise OfferPreparationError("Не удалось извлечь параметры автомобиля из письма.") from exc
    filters = restore_listing_reference(filters, NEW_CAR_MAX_MILEAGE_KM)
    filters = apply_mileage_default(resolve_catalog_model(filters))
    filters = restore_request_color_and_year(filters, datetime.now().year)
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


async def _analyze_detail(
    listing: CarListing,
    client: StructuredClient,
    timeout: int,
    limit: asyncio.Semaphore,
    cache: AnalysisCache | None,
) -> CarListing:
    """Обогащает описание или сохраняет исходную карточку при сбое анализа."""
    if not listing.description_original.strip():
        return listing
    try:
        async with limit:
            result, _ = await asyncio.wait_for(
                analyze_listing(listing, client, cache) if cache else analyze_listing(listing, client),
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


class _PhotoClient:
    """Ограничивает время ретуши в почтовом подборе."""

    def __init__(self, settings: Settings) -> None:
        """Создаёт клиент проверки и задаёт предел одного редактирования в секундах."""
        self.client = photo_client(settings)
        self.editor = photo_client(
            settings.model_copy(
                update={"codex_photo_timeout_seconds": settings.leasing_retouch_timeout_seconds},
            ),
        )

    async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
        """Проверяет партию фотографий."""
        return await self.client.run(messages, images)

    async def edit_image(self, prompt: str, image: bytes) -> bytes:
        """Даёт каждому редактированию независимый срок для завершения."""
        return await self.editor.edit_image(prompt, image)


class _OfferPhotos:
    """Проверяет галерею только после подтверждения кандидата и цены."""

    def __init__(
        self,
        settings: Settings,
        filters: CarSearchFilters,
        cache: AnalysisCache | None,
    ) -> None:
        """Задаёт общий срок проверки одной машины и требования к цветам."""
        self.client = _PhotoClient(settings)
        self.colors = photo_color_requirements(filters)
        self.cache = cache
        self.timeout = settings.leasing_gallery_timeout_seconds
        self.mode = settings.leasing_photo_mode

    async def get(self, listing: CarListing) -> ReviewedPhotos:
        """Передаёт Codex всю доступную выборку, чтобы проверить запасные обложки."""
        start = monotonic()
        full = self.mode == "codex" or self.colors.requested
        urls = list(listing.photos if full else listing.photos[:12])
        colors = self.colors.for_listing(listing)
        try:
            if self.mode == "hybrid":
                async with asyncio.timeout(self.timeout):
                    return await prepare_hybrid_photos(
                        urls, self.client, colors=colors, cache=self.cache, prioritize_cover=True,
                    )
            if self.cache:
                return await prepare_reviewed_photos(
                    urls, self.client, colors=colors, cache=self.cache,
                )
            if self.colors.requested:
                return await prepare_reviewed_photos(urls, self.client, colors=colors)
            return await prepare_reviewed_photos(urls, self.client)
        finally:
            log.info(
                "Галерея source=%s id=%s duration_seconds=%.1f",
                listing.source, listing.external_id, monotonic() - start,
            )


async def _render_candidate(
    chosen: LeasingCandidate,
    total: Decimal,
    filters: CarSearchFilters,
    report_stage: ReportStage,
    diagnostics: OfferDiagnostics,
    photos: _OfferPhotos,
) -> PreparedOffer | CandidatePhotoRejection:
    """Проверяет пожелания по цветам и обложку по фотографиям до формирования PDF."""
    await report_stage(OfferStage.PREPARING_PHOTOS)
    colors = photo_color_requirements(filters)
    for attempt in range(2):
        try:
            selected_photos = await photos.get(chosen.listing)
            break
        except (TimeoutError, OSError, ValueError, RuntimeError) as exc:
            log.warning(
                "Ошибка галереи id=%s attempt=%s error=%s",
                chosen.listing.external_id, attempt + 1, type(exc).__name__,
            )
    else:
        diagnostics.observe(chosen.listing, reason="Две попытки проверки фото не удались.")
        return CandidatePhotoRejection.COVER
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
        finish = (
            selected_photos.finish if isinstance(selected_photos, ReviewedPhotos) else PaintFinish()
        )
        if isinstance(selected_photos, ReviewedPhotos) and selected_photos.catalog_interior_color:
            interior = colors.for_listing(chosen.listing).catalog_interior
            log.info(
                "Цвет салона по опциям source=%s id=%s interior=%s",
                chosen.listing.source,
                chosen.listing.external_id,
                interior,
            )
        reason = describe_photo_color_rejection(colors, body, interior, finish)
        log.info(
            "Leasing photo colors source=%s id=%s body=%s interior=%s finish=%s accepted=%s",
            chosen.listing.source,
            chosen.listing.external_id,
            body,
            interior,
            finish,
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
        if not pdf:
            raise ValueError("Пустой PDF")
    except (OSError, ValueError, RuntimeError):
        log.exception("Не удалось сформировать PDF id=%s", chosen.listing.external_id)
        diagnostics.observe(chosen.listing, reason="Не удалось сформировать PDF для карточки.")
        return CandidatePhotoRejection.PDF
    vehicle = display_vehicle(chosen.listing)
    name = f"{vehicle.make} {vehicle.model}"
    return PreparedOffer(
        pdf=pdf,
        listing_url=chosen.listing.source_url or None,
        vehicle=f"{name}, {vehicle.year}" if vehicle.year else name,
        price_rub=total,
        listing_price_rub=chosen.listing.price,
        listing_city=chosen.listing.city,
        seller_type=seller_type(chosen.listing) or SellerType.UNKNOWN,
    )


@dataclass(frozen=True)
class _OfferRequest:
    """Общие условия расчёта и результаты источников в пределах одной заявки."""

    settings: Settings
    vat: Decimal
    markup: Markup
    report_stage: ReportStage
    diagnostics: OfferDiagnostics
    excluded_sellers: SellerRules
    result_cache: Cache | None
    modifications: ModificationReview
    read_avito: ReadAvitoListing | None = None
    cards: _OfferCards = field(default_factory=_OfferCards)
    best_price: Decimal | None = None

    def price(self, candidate: LeasingCandidate) -> Decimal:
        """Рассчитывает цену для сравнения с бюджетом и печати."""
        return final_price(candidate, self.vat, self.markup)


async def _refresh_candidate(
    request: _OfferRequest,
    provider: Provider,
    listing: CarListing,
    filters: CarSearchFilters,
    semaphore: asyncio.Semaphore,
    analyze_detail: Callable[[CarListing], Awaitable[CarListing]],
) -> LeasingCandidate | None:
    """Перепроверяет параметры объявления и сохраняет причины отсева."""
    diagnostics = request.diagnostics
    fresh = await _load_detail(
        provider,
        listing,
        semaphore,
        fresh_only=True,
    )
    if isinstance(fresh, _ExcludedDetail):
        diagnostics.observe(listing, reason=fresh.reason)
        return None
    if fresh is None:
        diagnostics.observe(listing, reason="Не удалось повторно загрузить карточку.")
        return None
    if is_out_of_stock(fresh):
        diagnostics.observe(fresh, reason=OUT_OF_STOCK_REASON)
        return None
    if _outside_publication_period(fresh, filters):
        diagnostics.observe(fresh, reason="Объявление опубликовано раньше заданного периода.")
        return None
    if seller_reason := seller_exclusion_reason(fresh, request.excluded_sellers):
        diagnostics.observe(fresh, reason=seller_reason)
        return None
    fresh = await analyze_detail(fresh)
    if _excluded_location(fresh):
        diagnostics.observe(fresh, reason="Местоположение исключено из подбора.")
        return None
    (reasons,) = await request.modifications.rejections([fresh], filters)
    if reasons:
        diagnostics.observe(
            fresh, reason=describe_filter_rejection(reasons)
        )
        return None
    refusal = matches_required_evidence(fresh, filters)
    if refusal and (refusal != "interior_color_unconfirmed" or not fresh.photos):
        diagnostics.observe(fresh, reason=describe_interior_rejection(refusal))
        return None
    return _verified_candidate(fresh, filters)


async def _refresh_selected_candidate(
    request: _OfferRequest,
    chosen: LeasingCandidate,
    candidates: list[LeasingCandidate],
    filters: CarSearchFilters,
    refreshed: set[tuple[str, str]],
    detail_limit: asyncio.Semaphore,
    analyze_detail: Callable[[CarListing], Awaitable[CarListing]],
) -> bool:
    """Обновляет выбранную карточку один раз и заменяет её в текущем наборе кандидатов."""
    identity = (chosen.listing.source, chosen.listing.external_id)
    provider = request.cards.providers.get(identity)
    if identity in refreshed or provider is None:
        return False
    refreshed.add(identity)
    updated = await _refresh_candidate(
        request, provider, chosen.listing, filters, detail_limit, analyze_detail,
    )
    candidates.remove(chosen)
    if updated is not None:
        candidates.append(updated)
    return True


def _has_proposal_equipment(chosen: LeasingCandidate, diagnostics: OfferDiagnostics) -> bool:
    """Проверяет оснащение выбранной карточки и записывает причину отказа."""
    if proposal_features(chosen.listing):
        return True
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
    return False


async def _select_offer(
    request: _OfferRequest,
    candidates: list[LeasingCandidate],
    filters: CarSearchFilters,
    analyze_detail: Callable[[CarListing], Awaitable[CarListing]],
    trim_review: TrimReview | None,
    refreshed: set[tuple[str, str]],
    remaining_price: Decimal | None,
    photos: _OfferPhotos,
) -> PreparedOffer | None:
    """Перепроверяет выбранную карточку и ищет следующую при отсутствии оснащения или обложки."""
    diagnostics = request.diagnostics
    had_confirmed_candidate = False
    needs_color_check = photo_color_requirements(filters).requested
    pdf_failed = False
    missing_equipment = False
    rejection: str | None = None
    detail_limit = asyncio.Semaphore(1)
    while candidates:
        confirmed = [
            item for item in candidates if not matches_required_evidence(item.listing, filters)
        ]
        chosen = select_candidate(candidates, vat_rate=request.vat, markup=request.markup)
        if chosen is None:
            break
        if exceeds_offer_limit(request.price(chosen), filters.budget_rub):
            rejection = "После обновления цена выше бюджета на 15% или более."
            diagnostics.observe(chosen.listing, reason=rejection)
            candidates.remove(chosen)
            continue
        if remaining_price is not None and request.price(chosen) >= remaining_price:
            # Сохраняем обновлённых кандидатов до сравнения со следующей группой.
            return None
        # При допуске по каталогу подтверждение относится только к текущей версии карточки.
        if trim_review is None and not (
            filters.modification and _rejection_reasons(chosen.listing, filters)
        ):
            had_confirmed_candidate |= bool(confirmed) and not needs_color_check
        if await _refresh_selected_candidate(
            request, chosen, candidates, filters, refreshed, detail_limit, analyze_detail,
        ):
            continue
        if request.best_price is not None and request.price(chosen) >= request.best_price:
            # Цена и НДС могли измениться при перепроверке. Равная цена не улучшает готовое КП.
            diagnostics.record_skip(chosen.listing, "После проверки цена не ниже готового КП.")
            candidates.remove(chosen)
            continue
        if trim_review:
            await trim_review.load([chosen.listing])
            if not trim_review.confirmed(chosen.listing, diagnostics):
                candidates.remove(chosen)
                continue
        had_confirmed_candidate |= bool(confirmed) and not needs_color_check
        try:
            verified = await confirm_offer_location(chosen.listing, filters.city, request.read_avito)
        except ListingExcluded as exc:
            rejection = str(exc)
            diagnostics.observe(chosen.listing, reason=rejection)
            candidates.remove(chosen)
            continue
        verified_candidate = replace(chosen, listing=verified)
        if not _has_proposal_equipment(verified_candidate, diagnostics):
            missing_equipment = True
            had_confirmed_candidate |= bool(confirmed)
            candidates.remove(chosen)
            continue
        calculation = calculate_offer(
            verified.price, chosen.vat, request.vat, request.markup,
        )
        log.info(
            "Leasing selected source=%s id=%s score=%s final_price=%s",
            chosen.listing.source,
            chosen.listing.external_id,
            chosen.score,
            calculation.total_rub,
        )
        offer = await _render_candidate(
            verified_candidate,
            calculation.total_rub,
            filters,
            request.report_stage,
            diagnostics,
            photos,
        )
        if isinstance(offer, PreparedOffer):
            return replace(offer, calculation=calculation)
        pdf_failed |= offer == CandidatePhotoRejection.PDF
        had_confirmed_candidate |= offer == CandidatePhotoRejection.COVER
        candidates.remove(chosen)
        if candidates:
            await request.report_stage(OfferStage.ANALYZING_LISTINGS)
    if pdf_failed:
        raise NoPreparedOffer("Не удалось сформировать PDF подходящих автомобилей.")
    if had_confirmed_candidate:
        if missing_equipment:
            raise NoPreparedOffer("Не удалось получить оснащение подходящих автомобилей.")
        if rejection:
            raise NoPreparedOffer(rejection)
        raise NoPreparedOffer("Не найдено подходящее объявление с проверенным основным фото.")
    return None


async def _confirmed_trims(
    candidates: list[LeasingCandidate],
    trim_review: TrimReview,
    diagnostics: OfferDiagnostics,
) -> list[LeasingCandidate]:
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
    request: _OfferRequest,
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
            if request.price(_verified_candidate(car, filters)) < request.best_price:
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
) -> PreparedOffer:
    """Готовит КП по свежей карточке, пропуская поиск и сверку с критериями письма."""
    if is_out_of_stock(listing):
        raise NoPreparedOffer(OUT_OF_STOCK_REASON)
    if seller_reason := seller_exclusion_reason(listing, excluded_sellers):
        raise NoPreparedOffer(seller_reason)
    if _excluded_location(listing):
        raise NoPreparedOffer("Местоположение исключено из подбора.")
    if listing.demonstration or listing.currency != "RUB" or listing.price <= 0:
        raise NoPreparedOffer("Не удалось подтвердить цену автомобиля в рублях.")
    filters = CarSearchFilters()
    request = _OfferRequest(
        settings, vat, markup, report_stage, OfferDiagnostics(), excluded_sellers, result_cache,
        ModificationReview(filters, None),
    )
    offer = await _prepare_details(request, [listing], filters, None, set(), 1)
    if offer is None or not offer.pdf.startswith(b"%PDF-"):
        raise NoPreparedOffer("Не удалось подготовить PDF по выбранному объявлению.")
    return offer


async def _prepare_details(
    request: _OfferRequest,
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
    timeout = max(settings.codex_timeout_seconds, 90)
    analysis_client = leasing_client(settings.model_copy(update={"codex_timeout_seconds": timeout}))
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
            listing, analysis_client, timeout + 5, analysis_limit, text_cache,
        )

    candidates: list[LeasingCandidate] = []
    colors = photo_color_requirements(filters)
    failure: NoPreparedOffer | None = None
    for shortlist, remaining_price in _analysis_batches(details, filters, vat, markup):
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
            _eligible_candidates(analyzed, filters, vat, markup, diagnostics, reasons),
        )
        if trim_review:
            candidates = await _confirmed_trims(candidates, trim_review, diagnostics)
        log.info(
            "Leasing search: providers=%s listings=%s details=%s eligible=%s photo_pending=%s",
            provider_count,
            len(cards.details),
            detail_count,
            len(candidates),
            len(candidates) if colors.requested else 0,
        )
        photos = _OfferPhotos(settings, filters, gallery_cache)
        try:
            offer = await _select_offer(
                request, candidates, filters, analyze_detail, trim_review,
                refreshed, remaining_price, photos,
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


@dataclass
class _OfferSelection:
    """Хранит лучшее проверенное КП по одной машине между партиями и расширениями поиска."""

    request: _OfferRequest
    trim_review: TrimReview | None
    on_prepared: Callable[[PreparedOffer], None] | None
    failure: NoPreparedOffer | None = None
    best: PreparedOffer | None = None

    @property
    def best_price(self) -> Decimal | None:
        """Возвращает цену готового КП в рублях для сравнения со следующей партией."""
        return self.best.price_rub if self.best else None

    async def try_results(
        self,
        results: dict[str, SearchResult],
        attempt: CarSearchFilters,
    ) -> PreparedOffer | None:
        """Возвращает КП в бюджете, сохраняя допустимое превышение для конца поиска."""
        request = self.request
        cards = request.cards
        ranked = _prioritize_details(
            results,
            attempt,
            request.diagnostics,
            request.excluded_sellers,
            vat=request.vat,
            markup=request.markup,
            excluded_keys=frozenset(cards.attempted),
        )
        for index, (batch, lower_bound) in enumerate(_detail_batches(ranked, request.markup)):
            log.info(
                "Leasing detail batch: eligible=%s batch=%s selected=%s total_selected=%s",
                len(ranked),
                index + 1,
                len(batch),
                len(cards.attempted) + len(batch),
            )
            await request.report_stage(OfferStage.LOADING_LISTINGS)
            await cards.load_batch(results, batch, request.diagnostics, refresh=index == 0)
            try:
                offer = await _prepare_from_results(
                    replace(request, best_price=self.best_price),
                    results,
                    attempt,
                    self.trim_review if attempt.trim_level == "maximum" else None,
                )
            except NoPreparedOffer as error:
                self.failure = error
                offer = None
            if offer is not None:
                if offer.price_rub is None:
                    return offer
                if self.best_price is None or offer.price_rub < self.best_price:
                    self.best = offer
                    if self.on_prepared is not None and offer.pdf:
                        self.on_prepared(offer)
            if lower_bound is None or (
                self.best_price is not None and self.best_price <= lower_bound
            ):
                break
        if (
            self.best_price is not None
            and attempt.budget_rub is not None
            and self.best_price > attempt.budget_rub
        ):
            return None
        return self.best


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
    filters = (
        await _extract_filters(text, settings, result_cache)
        if result_cache is not None
        else await _extract_filters(text, settings)
    )
    trim_review = await _load_trim_review(trim_catalog, filters)
    names = _provider_names(settings)
    request = _OfferRequest(
        settings, vat, markup, report_stage, diagnostics, excluded_sellers, result_cache,
        ModificationReview(filters, modification_catalog), read_avito,
    )
    provider_factory = request_providers(provider_factory or get_provider)
    selection = _OfferSelection(request, trim_review, on_prepared)

    for attempt in offer_search_attempts(filters):
        try:
            results = await _search_marketplaces(
                names,
                attempt,
                report_progress,
                diagnostics=diagnostics,
                provider_factory=provider_factory,
            )
        except OfferPreparationError:
            if selection.best is None:
                raise
            log.warning("Площадки недоступны при расширении поиска, сохранено готовое КП")
            return selection.best
        if offer := await selection.try_results(results, attempt):
            return offer
        if "codex" not in results or not photo_color_requirements(attempt).interior.requested:
            continue
        provider, _ = results["codex"]
        if not isinstance(provider, SupplementalSearchProvider):
            continue
        await report_stage(OfferStage.SEARCHING)
        try:
            new_listings = await provider.search_additional(_marketplace_filters(attempt))
        except ProviderUnavailable as error:
            diagnostics.record_failure("codex", _provider_failure_reason(error))
            await report_stage(OfferStage.SEARCHING)
            log.warning("Leasing supplemental search unavailable: %s", _exception_types(error))
            continue
        diagnostics.record_listings("codex", new_listings)
        await report_stage(OfferStage.SEARCHING)
        if new_listings:
            supplemental: dict[str, SearchResult] = {"codex": (provider, new_listings)}
            if offer := await selection.try_results(supplemental, attempt):
                return offer
    if selection.best is not None:
        return selection.best
    if request.cards.load_failed and not request.cards.details:
        raise OfferPreparationError(
            "Поиск нашёл объявления, но не удалось загрузить их карточки для подготовки КП."
        )
    if selection.failure:
        raise selection.failure
    return None
