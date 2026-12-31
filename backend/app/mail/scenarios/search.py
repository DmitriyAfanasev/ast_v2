"""Подбор автомобилей с отдельным сроком на каждую позицию."""

import asyncio
import logging
from time import monotonic

from app.core.logging import log_context
from app.domain.schemas import CarSearchFilters
from app.domain.seller_exclusions import SellerRules
from app.mail.messages import ClaimedMail
from app.mail.offers import VehicleResult
from app.mail.processing_ports import ProcessingStore
from app.mail.scenarios.dependencies import MailProcessing
from app.offers.contracts import NoPreparedOffer, PreparedOffer
from app.offers.diagnostics.report import OfferDiagnostics
from app.offers.progress import OfferStage, ProviderProgress
from app.offers.search.contracts import OfferPreparationError
from app.services.offer_workflow import prepare_offer

log = logging.getLogger("app.mail.worker")


def _update_deadline(
    budget: asyncio.Timeout,
    stage: OfferStage,
    remaining: float | None,
) -> float | None:
    """Приостанавливает лимит на фото и PDF и возвращает остаток времени в секундах.

    :param budget: Бюджет покупателя.
    :param stage: Этап обработки заявки.
    :param remaining: Оставшееся время в секундах или None без ограничения.
    :returns: Крайний срок обновления, если есть, иначе None.
    """
    end = budget.when()
    now = asyncio.get_running_loop().time()
    if stage in (OfferStage.PREPARING_PHOTOS, OfferStage.CREATING_PDF):
        if end is not None:
            remaining = max(0.0, end - now)
            budget.reschedule(None)
    elif remaining is not None:
        budget.reschedule(now + remaining)
        remaining = None
    return remaining


async def _search_vehicle(
    store: ProcessingStore,
    claim: ClaimedMail,
    processing: MailProcessing,
    filters: CarSearchFilters,
    excluded_sellers: SellerRules,
    totals: OfferDiagnostics,
    deadline: float,
    *,
    next_vehicle: bool,
) -> VehicleResult:
    """Изолирует таймер, диагностику и промежуточное КП одной машины от остальных.

    :param store: Хранилище состояния почтового ящика.
    :param claim: Захваченное письмо с токеном обработки.
    :param processing: Зависимости обработки почтовой заявки.
    :param filters: Условия поиска автомобиля.
    :param excluded_sellers: Правила исключения продавцов.
    :param totals: Сводные показатели.
    :param deadline: Предельный момент по монотонным часам цикла событий.
    :param next_vehicle: Начинается ли поиск следующей позиции.
    :returns: Результат подбора для одной позиции.
    """
    name = f"{filters.brand} {filters.model}"
    diagnostics = OfferDiagnostics(budget_rub=filters.budget_rub)
    prepared: PreparedOffer | None = None
    budget = asyncio.timeout_at(deadline)
    remaining: float | None = None

    def remember_offer(candidate: PreparedOffer) -> None:
        """Сохраняет готовое КП на случай истечения срока в следующей партии.

        :param candidate: Кандидат для подготовки КП.
        """
        nonlocal prepared
        prepared = candidate

    async def report_progress(stage: OfferStage, providers: ProviderProgress | None) -> None:
        """Исключает фото и PDF из срока поиска и суммирует выдачу площадок по письму.

        :param stage: Этап обработки заявки.
        :param providers: Площадки текущего поиска.
        """
        nonlocal remaining, next_vehicle
        remaining = _update_deadline(budget, stage, remaining)
        results = None
        if stage == OfferStage.SEARCHING:
            totals.include_results(diagnostics)
            results = totals.search_results()
        await store.set_progress(
            claim,
            stage,
            providers,
            search_results=results or None,
            next_vehicle=next_vehicle,
        )
        next_vehicle = next_vehicle and stage != OfferStage.SEARCHING
        log.info("Этап обработки заявки: %s", stage.value)

    try:
        async with budget:
            offer = await prepare_offer(
                filters,
                processing.settings,
                processing.pricing.offer_vat_rate,
                processing.pricing.markup,
                report_progress=report_progress,
                on_prepared=remember_offer,
                diagnostics=diagnostics,
                excluded_sellers=excluded_sellers,
                trim_catalog=processing.trim_catalog,
                result_cache=processing.result_cache,
                provider_factory=processing.provider_factory,
                read_avito=processing.read_avito,
                modification_catalog=processing.modification_catalog,
                adapters=processing.adapters,
            )
    except processing.storage_errors:
        raise
    except NoPreparedOffer as exc:
        return VehicleResult(name, diagnostics, reason=str(exc))
    except OfferPreparationError as exc:
        log.warning("Не удалось подготовить КП: %s", type(exc).__name__)
        return VehicleResult(name, diagnostics, reason=str(exc), failed=True)
    except TimeoutError:
        if not budget.expired() or prepared is None:
            return VehicleResult(
                name,
                diagnostics,
                reason="Превышено время обработки заявки.",
                failed=True,
            )
        log.warning("Срок поиска истёк, используем лучшее проверенное КП")
        offer = prepared
    except Exception:
        log.exception("Ошибка подбора автомобиля")
        return VehicleResult(
            name,
            diagnostics,
            reason="Не удалось обработать заявку и подготовить КП.",
            failed=True,
        )
    return VehicleResult(name, diagnostics, offer if offer and offer.pdf else None)


async def search_vehicles(
    store: ProcessingStore,
    claim: ClaimedMail,
    processing: MailProcessing,
    requests: list[CarSearchFilters | None],
    excluded_sellers: SellerRules,
    deadline: float,
) -> list[VehicleResult]:
    """Обрабатывает позиции письма последовательно, сохраняя место каждой ошибки.

    :param store: Хранилище состояния почтового ящика.
    :param claim: Захваченное письмо с токеном обработки.
    :param processing: Зависимости обработки почтовой заявки.
    :param requests: Заявки по отдельным автомобилям.
    :param excluded_sellers: Правила исключения продавцов.
    :param deadline: Предельный момент по монотонным часам цикла событий.
    :returns: Результаты подбора по автомобилям.
    """
    loop = asyncio.get_running_loop()
    settings = processing.settings
    totals = OfferDiagnostics()
    results: list[VehicleResult] = []
    for index, filters in enumerate(requests, 1):
        if filters is None:
            results.append(
                VehicleResult(
                    f"Позиция №{index}",
                    OfferDiagnostics(),
                    reason="Не удалось извлечь параметры автомобиля из письма.",
                    failed=True,
                ),
            )
            continue
        if index > 1:
            deadline = loop.time() + settings.offer_search_timeout_seconds
        with log_context(vehicle_index=index):
            started = monotonic()
            result = await _search_vehicle(
                store,
                claim,
                processing,
                filters,
                excluded_sellers,
                totals,
                deadline,
                next_vehicle=index > 1,
            )
            results.append(result)
            log.info(
                "Поиск завершён: КП=%s duration_seconds=%.1f",
                bool(result.offer),
                monotonic() - started,
            )
    return results
