"""Повторная проверка кандидата и выбор причины отказа."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from decimal import Decimal

from app.domain.errors import ListingExcluded
from app.domain.listing_data import is_out_of_stock
from app.domain.offer_calculation import calculate_offer, exceeds_offer_limit
from app.domain.photo_colors import photo_color_requirements
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.cards.loading import ExcludedDetail
from app.offers.cards.rules import (
    OUT_OF_STOCK_REASON,
    excluded_location,
    outside_publication_period,
    rejection_reasons,
    seller_exclusion_reason,
    verified_candidate,
)
from app.offers.contracts import (
    CandidatePhotoRejection,
    NoPreparedOffer,
    OfferRequest,
    PreparedOffer,
    ReportStage,
)
from app.offers.diagnostics.report import (
    OfferDiagnostics,
    describe_filter_rejection,
    describe_interior_rejection,
)
from app.offers.location import confirm_offer_location
from app.offers.models import OfferCandidate
from app.offers.progress import OfferStage
from app.offers.search.contracts import Provider
from app.offers.selection.eligibility import matches_required_evidence
from app.offers.selection.pricing import select_candidate
from app.offers.trim_review import TrimReview
from app.offers.vehicle import proposal_features

log = logging.getLogger("app.services.offer_workflow")


async def _refresh_candidate(
    request: OfferRequest,
    provider: Provider,
    listing: CarListing,
    filters: CarSearchFilters,
    semaphore: asyncio.Semaphore,
    analyze_detail: Callable[[CarListing], Awaitable[CarListing]],
) -> OfferCandidate | None:
    """Перепроверяет параметры объявления и сохраняет причины отсева.

    :param request: Обрабатываемый запрос.
    :param provider: Клиент площадки объявлений.
    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :param semaphore: Ограничитель числа одновременных запросов.
    :param analyze_detail: Анализ описания подробной карточки.
    :returns: Кандидат для подготовки КП, если есть, иначе None.
    """
    diagnostics = request.diagnostics
    fresh = await request.cards.load_detail(
        provider,
        listing,
        semaphore,
        fresh_only=True,
    )
    if isinstance(fresh, ExcludedDetail):
        diagnostics.observe(listing, reason=fresh.reason)
        return None
    if fresh is None:
        diagnostics.observe(listing, reason="Не удалось повторно загрузить карточку.")
        return None
    if is_out_of_stock(fresh):
        diagnostics.observe(fresh, reason=OUT_OF_STOCK_REASON)
        return None
    if outside_publication_period(fresh, filters):
        diagnostics.observe(fresh, reason="Объявление опубликовано раньше заданного периода.")
        return None
    if seller_reason := seller_exclusion_reason(fresh, request.excluded_sellers):
        diagnostics.observe(fresh, reason=seller_reason)
        return None
    fresh = await analyze_detail(fresh)
    if excluded_location(fresh):
        diagnostics.observe(fresh, reason="Местоположение исключено из подбора.")
        return None
    (reasons,) = await request.modifications.rejections([fresh], filters)
    if reasons:
        diagnostics.observe(fresh, reason=describe_filter_rejection(reasons))
        return None
    refusal = matches_required_evidence(fresh, filters)
    if refusal and (refusal != "interior_color_unconfirmed" or not fresh.photos):
        diagnostics.observe(fresh, reason=describe_interior_rejection(refusal))
        return None
    return verified_candidate(fresh, filters)


async def _refresh_selected_candidate(
    request: OfferRequest,
    chosen: OfferCandidate,
    candidates: list[OfferCandidate],
    filters: CarSearchFilters,
    refreshed: set[tuple[str, str]],
    detail_limit: asyncio.Semaphore,
    analyze_detail: Callable[[CarListing], Awaitable[CarListing]],
) -> bool:
    """Обновляет выбранную карточку один раз и заменяет её в текущем наборе кандидатов.

    :param request: Обрабатываемый запрос.
    :param chosen: Выбранный кандидат.
    :param candidates: Кандидаты текущего этапа.
    :param filters: Условия поиска автомобиля.
    :param refreshed: Карточки с повторно проверенной ценой.
    :param detail_limit: Ограничитель числа одновременных запросов.
    :param analyze_detail: Анализ описания подробной карточки.
    :returns: True, если выбранная карточка обновлена.
    """
    identity = (chosen.listing.source, chosen.listing.external_id)
    provider = request.cards.providers.get(identity)
    if identity in refreshed or provider is None:
        return False
    refreshed.add(identity)
    updated = await _refresh_candidate(
        request,
        provider,
        chosen.listing,
        filters,
        detail_limit,
        analyze_detail,
    )
    candidates.remove(chosen)
    if updated is not None:
        candidates.append(updated)
    return True


def _has_proposal_equipment(chosen: OfferCandidate, diagnostics: OfferDiagnostics) -> bool:
    """Проверяет оснащение выбранной карточки и записывает причину отказа.

    :param chosen: Выбранный кандидат.
    :param diagnostics: Накопленные результаты и причины отсева.
    :returns: True, если есть оснащение для КП.
    """
    if proposal_features(chosen.listing):
        return True
    diagnostics.observe(
        chosen.listing,
        reason="Нет подтверждённых сведений об оснащении для КП.",
    )
    log.warning(
        "Offer candidate source=%s id=%s url=%s cannot prepare offer: equipment list unavailable",
        chosen.listing.source,
        chosen.listing.external_id,
        chosen.listing.source_url,
    )
    return False


@dataclass
class CandidateFailures:
    """Сохраняет причины отказов партии и приоритет итоговой ошибки.

    :ivar had_confirmed_candidate: Был ли подтверждённый кандидат.
    :ivar pdf_failed: Признак ошибки формирования PDF.
    :ivar missing_equipment: Недостающее оснащение.
    :ivar rejection: Причина отклонения.
    """

    had_confirmed_candidate: bool = False
    pdf_failed: bool = False
    missing_equipment: bool = False
    rejection: str | None = None

    def raise_if_confirmed(self) -> None:
        """Сообщает о сорванном КП, позволяя продолжить поиск при отсутствии совпадений.

        :raises NoPreparedOffer: Не осталось подходящих предложений.
        """
        if self.pdf_failed:
            raise NoPreparedOffer("Не удалось сформировать PDF подходящих автомобилей.")
        if self.had_confirmed_candidate:
            if self.missing_equipment:
                raise NoPreparedOffer("Не удалось получить оснащение подходящих автомобилей.")
            if self.rejection:
                raise NoPreparedOffer(self.rejection)
            raise NoPreparedOffer("Не найдено подходящее объявление с проверенным основным фото.")


type RenderCandidate = Callable[
    [OfferCandidate, Decimal, CarSearchFilters, ReportStage, OfferDiagnostics],
    Awaitable[PreparedOffer | CandidatePhotoRejection],
]


async def _prepare_document(
    request: OfferRequest,
    chosen: OfferCandidate,
    filters: CarSearchFilters,
    render: RenderCandidate,
) -> PreparedOffer | CandidatePhotoRejection:
    """Рассчитывает цену проверенной машины и сохраняет расчёт с готовым документом.

    :param request: Обрабатываемый запрос.
    :param chosen: Выбранный кандидат.
    :param filters: Условия поиска автомобиля.
    :param render: Формирование PDF.
    :returns: Готовое предложение или причина отказа по снимкам.
    """
    calculation = calculate_offer(
        chosen.listing.price,
        chosen.vat,
        request.vat,
        request.markup,
    )
    log.info(
        "Offer selected source=%s id=%s score=%s final_price=%s",
        chosen.listing.source,
        chosen.listing.external_id,
        chosen.score,
        calculation.total_rub,
    )
    offer = await render(
        chosen,
        calculation.total_rub,
        filters,
        request.report_stage,
        request.diagnostics,
    )
    if isinstance(offer, PreparedOffer):
        return replace(offer, calculation=calculation)
    return offer


async def _verify_candidate(
    request: OfferRequest,
    chosen: OfferCandidate,
    filters: CarSearchFilters,
    trim_review: TrimReview | None,
    failures: CandidateFailures,
    confirmed: bool,
    needs_color_check: bool,
) -> OfferCandidate | None:
    """Сверяет цену, комплектацию, адрес и оснащение после обновления карточки.

    :param request: Обрабатываемый запрос.
    :param chosen: Выбранный кандидат.
    :param filters: Условия поиска автомобиля.
    :param trim_review: Правила проверки комплектации.
    :param failures: Причины отказа по кандидатам.
    :param confirmed: Подтверждённые данные.
    :param needs_color_check: Нужна ли проверка цвета.
    :returns: Кандидат для подготовки КП, если есть, иначе None.
    """
    diagnostics = request.diagnostics
    if request.best_price is not None and request.price(chosen) >= request.best_price:
        # Цена и НДС могли измениться при перепроверке. Равная цена не улучшает готовое КП.
        diagnostics.record_skip(chosen.listing, "После проверки цена не ниже готового КП.")
        return None
    if trim_review:
        await trim_review.load([chosen.listing])
        if not trim_review.confirmed(chosen.listing, diagnostics):
            return None
    failures.had_confirmed_candidate |= confirmed and not needs_color_check
    try:
        verified = await confirm_offer_location(chosen.listing, filters.city, request.read_avito)
    except ListingExcluded as exc:
        failures.rejection = str(exc)
        diagnostics.observe(chosen.listing, reason=failures.rejection)
        return None
    verified_candidate = replace(chosen, listing=verified)
    if not _has_proposal_equipment(verified_candidate, diagnostics):
        failures.missing_equipment = True
        failures.had_confirmed_candidate |= confirmed
        return None
    return verified_candidate


async def evaluate_candidates(
    request: OfferRequest,
    candidates: list[OfferCandidate],
    filters: CarSearchFilters,
    analyze_detail: Callable[[CarListing], Awaitable[CarListing]],
    trim_review: TrimReview | None,
    refreshed: set[tuple[str, str]],
    remaining_price: Decimal | None,
    render: RenderCandidate,
) -> PreparedOffer | None:
    """Перепроверяет выбранную карточку и ищет следующую при отсутствии оснащения или обложки.

    :param request: Обрабатываемый запрос.
    :param candidates: Кандидаты текущего этапа.
    :param filters: Условия поиска автомобиля.
    :param analyze_detail: Анализ описания подробной карточки.
    :param trim_review: Правила проверки комплектации.
    :param refreshed: Карточки с повторно проверенной ценой.
    :param remaining_price: Оставшийся ценовой ориентир.
    :param render: Формирование PDF.
    :returns: Подготовленное КП или None, если подходящий вариант не найден.
    """
    diagnostics = request.diagnostics
    failures = CandidateFailures()
    needs_color_check = photo_color_requirements(filters).requested
    detail_limit = asyncio.Semaphore(1)
    while candidates:
        confirmed = any(not matches_required_evidence(item.listing, filters) for item in candidates)
        chosen = select_candidate(candidates, vat_rate=request.vat, markup=request.markup)
        if chosen is None:
            break
        if exceeds_offer_limit(request.price(chosen), filters.budget_rub):
            failures.rejection = "После обновления цена выше бюджета на 15% или более."
            diagnostics.observe(chosen.listing, reason=failures.rejection)
            candidates.remove(chosen)
            continue
        if remaining_price is not None and request.price(chosen) >= remaining_price:
            # Сохраняем обновлённых кандидатов до сравнения со следующей группой.
            return None
        # При допуске по каталогу подтверждение относится только к текущей версии карточки.
        if trim_review is None and not (
            filters.modification and rejection_reasons(chosen.listing, filters)
        ):
            failures.had_confirmed_candidate |= confirmed and not needs_color_check
        if await _refresh_selected_candidate(
            request,
            chosen,
            candidates,
            filters,
            refreshed,
            detail_limit,
            analyze_detail,
        ):
            continue
        verified_candidate = await _verify_candidate(
            request,
            chosen,
            filters,
            trim_review,
            failures,
            confirmed,
            needs_color_check,
        )
        if verified_candidate is None:
            candidates.remove(chosen)
            continue
        offer = await _prepare_document(request, verified_candidate, filters, render)
        if isinstance(offer, PreparedOffer):
            return offer
        failures.pdf_failed |= offer == CandidatePhotoRejection.PDF
        failures.had_confirmed_candidate |= offer == CandidatePhotoRejection.COVER
        candidates.remove(chosen)
        if candidates:
            await request.report_stage(OfferStage.ANALYZING_LISTINGS)
    failures.raise_if_confirmed()
    return None
