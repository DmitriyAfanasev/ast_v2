"""Обработка партий объявлений с учётом уже подтверждённой стоимости КП."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.domain.photo_colors import photo_color_requirements
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.batch_tasks import gather_batch
from app.offers.cards.analysis import eligible_candidates
from app.offers.cards.prioritization import analysis_batches
from app.offers.cards.rules import verified_candidate
from app.offers.contracts import NoPreparedOffer, OfferRequest, PreparedOffer
from app.offers.diagnostics.report import OfferDiagnostics
from app.offers.models import OfferCandidate
from app.offers.progress import OfferStage
from app.offers.scenarios.evaluate_candidate import RenderCandidate, evaluate_candidates
from app.offers.search.contracts import SearchResult
from app.offers.trim_review import TrimCatalog, TrimReview

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BatchOperations:
    """Ограничивает ресурсы анализа и подготовки документа одной партией.

    :ivar analyze: Операция анализа объявления.
    :ivar remember: Запись результата в кэш.
    :ivar render: Формирование PDF.
    """

    analyze: Callable[[CarListing], Awaitable[CarListing]]
    remember: Callable[[list[CarListing]], Awaitable[None]]
    render: RenderCandidate


type BatchFactory = Callable[[CarSearchFilters], BatchOperations]


async def _confirmed_trims(
    candidates: list[OfferCandidate],
    trim_review: TrimReview,
    diagnostics: OfferDiagnostics,
) -> list[OfferCandidate]:
    """Оставляет подтверждённые максимальные комплектации для точного подбора.

    :param candidates: Кандидаты текущего этапа.
    :param trim_review: Правила проверки комплектации.
    :param diagnostics: Накопленные результаты и причины отсева.
    :returns: Кандидаты, прошедшие отбор.
    """
    await trim_review.load([item.listing for item in candidates])
    confirmed = [item for item in candidates if trim_review.confirmed(item.listing, diagnostics)]
    log.info(
        "Проверка комплектации: до проверки=%s подтверждено=%s не подтверждено=%s",
        len(candidates),
        len(confirmed),
        len(candidates) - len(confirmed),
    )
    return confirmed


async def prepare_from_results(
    batch_factory: BatchFactory,
    request: OfferRequest,
    results: dict[str, SearchResult],
    filters: CarSearchFilters,
    trim_review: TrimReview | None,
) -> PreparedOffer | None:
    """Проверяет одну выборку объявлений и готовит предложение по подходящей машине.

    :param batch_factory: Создание операций для партии.
    :param request: Обрабатываемый запрос.
    :param results: Результаты обработки в исходном порядке.
    :param filters: Условия поиска автомобиля.
    :param trim_review: Правила проверки комплектации.
    :returns: Подготовленное КП или None, если подходящий вариант не найден.
    """
    cards, diagnostics = request.cards, request.diagnostics
    details = cards.available(filters, diagnostics, request.excluded_sellers)
    refreshed: set[tuple[str, str]] = set()
    # После первого КП сначала подтверждаем цену и НДС, до дорогого анализа текста.
    if filters.sort_by_price or request.best_price is not None:
        refreshed = await cards.price_snapshot(details, diagnostics)
        details = [
            car
            for car in cards.available(filters, diagnostics, request.excluded_sellers)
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
    return await prepare_details(
        batch_factory, request, details, filters, trim_review, refreshed, len(results)
    )


async def prepare_details(
    batch_factory: BatchFactory,
    request: OfferRequest,
    details: list[CarListing],
    filters: CarSearchFilters,
    trim_review: TrimReview | None,
    refreshed: set[tuple[str, str]],
    provider_count: int,
) -> PreparedOffer | None:
    """Анализирует загруженные карточки, проверяет фото и рассчитывает стоимость КП.

    :param batch_factory: Создание операций для партии.
    :param request: Обрабатываемый запрос.
    :param details: Подробные сведения об объявлениях.
    :param filters: Условия поиска автомобиля.
    :param trim_review: Правила проверки комплектации.
    :param refreshed: Карточки с повторно проверенной ценой.
    :param provider_count: Число источников.
    :returns: Подготовленное КП или None, если подходящий вариант не найден.
    """
    cards, diagnostics = request.cards, request.diagnostics
    vat, markup = request.vat, request.markup
    operations = batch_factory(filters)
    await operations.remember(details)
    detail_count = len(details)
    candidates: list[OfferCandidate] = []
    colors = photo_color_requirements(filters)
    failure: NoPreparedOffer | None = None
    for shortlist, remaining_price in analysis_batches(details, filters, vat, markup):
        await request.report_stage(OfferStage.ANALYZING_LISTINGS)
        analyzed = await gather_batch(
            *(cards.analyze(listing, filters, operations.analyze) for listing in shortlist),
        )
        await operations.remember(analyzed)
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
        try:
            offer = await evaluate_candidates(
                request,
                candidates,
                filters,
                operations.analyze,
                trim_review,
                refreshed,
                remaining_price,
                operations.render,
            )
        except NoPreparedOffer as error:
            failure = error
            offer = None
        if offer is not None:
            return offer
    if failure:
        raise failure
    return None


async def load_trim_review(
    trim_catalog: TrimCatalog | None,
    filters: CarSearchFilters,
) -> TrimReview | None:
    """Получает предварительный ориентир до загрузки объявлений.

    :param trim_catalog: Справочник комплектаций.
    :param filters: Условия поиска автомобиля.
    :returns: Результат сверки комплектации, если есть, иначе None.
    """
    trim_review = TrimReview(trim_catalog) if filters.trim_level == "maximum" else None
    if trim_review:
        await trim_review.load_request(filters)
        if trim_review.request_benchmark_result:
            log.info(
                "Предварительный ориентир по заявке: %s",
                trim_review.request_benchmark_result.equipment.name,
            )
    return trim_review
