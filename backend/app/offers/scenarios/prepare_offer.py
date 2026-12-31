"""Обход поисковых попыток и выбор лучшего готового предложения."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from decimal import Decimal

from app.domain.schemas import CarSearchFilters
from app.offers.cards.prioritization import detail_batches, prioritize_details
from app.offers.contracts import NoPreparedOffer, OfferRequest, PreparedOffer
from app.offers.progress import OfferStage
from app.offers.search.attempts import offer_search_attempts
from app.offers.search.contracts import OfferPreparationError, SearchResult
from app.offers.trim_review import TrimReview

log = logging.getLogger("app.services.offer_workflow")


type PrepareBatch = Callable[
    [OfferRequest, dict[str, SearchResult], CarSearchFilters, TrimReview | None],
    Awaitable[PreparedOffer | None],
]


@dataclass
class OfferSelection:
    """Хранит лучшее проверенное КП по одной машине между партиями и расширениями поиска.

    :ivar request: Обрабатываемый запрос.
    :ivar trim_review: Правила проверки комплектации.
    :ivar on_prepared: Обратный вызов для готового предложения.
    :ivar prepare_batch: Подготовка пакета предложений.
    :ivar failure: Причина отказа.
    :ivar best: Лучший вариант.
    """

    request: OfferRequest
    trim_review: TrimReview | None
    on_prepared: Callable[[PreparedOffer], None] | None
    prepare_batch: PrepareBatch
    failure: NoPreparedOffer | None = None
    best: PreparedOffer | None = None

    @property
    def best_price(self) -> Decimal | None:
        """Возвращает цену готового КП в рублях для сравнения со следующей партией.

        :returns: Лучшая найденная цена, если есть, иначе None.
        """
        return self.best.price_rub if self.best else None

    async def try_results(
        self,
        results: dict[str, SearchResult],
        attempt: CarSearchFilters,
    ) -> PreparedOffer | None:
        """Возвращает КП в бюджете, сохраняя допустимое превышение для конца поиска.

        :param results: Результаты обработки в исходном порядке.
        :param attempt: Условия поиска автомобиля.
        :returns: Подготовленное КП или None, если подходящий вариант не найден.
        """
        request = self.request
        cards = request.cards
        ranked = prioritize_details(
            results,
            attempt,
            request.diagnostics,
            request.excluded_sellers,
            vat=request.vat,
            markup=request.markup,
            excluded_keys=frozenset(cards.attempted),
        )
        for index, (batch, lower_bound) in enumerate(detail_batches(ranked, request.markup)):
            log.info(
                "Offer detail batch: eligible=%s batch=%s selected=%s total_selected=%s",
                len(ranked),
                index + 1,
                len(batch),
                len(cards.attempted) + len(batch),
            )
            await request.report_stage(OfferStage.LOADING_LISTINGS)
            await cards.load_batch(results, batch, request.diagnostics, refresh=index == 0)
            try:
                offer = await self.prepare_batch(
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

    def finish(self) -> PreparedOffer | None:
        """Возвращает запасной вариант либо сообщает об отказе загрузки или проверки.

        :returns: Подготовленное КП или None, если подходящий вариант не найден.
        :raises OfferPreparationError: Поиск нашёл объявления, но не удалось загрузить их карточки
            для подготовки КП.
        """
        if self.best is not None:
            return self.best
        if self.request.cards.load_failed and not self.request.cards.details:
            raise OfferPreparationError(
                "Поиск нашёл объявления, но не удалось загрузить их карточки для подготовки КП."
            )
        if self.failure:
            raise self.failure
        return None


type RunSearch = Callable[[CarSearchFilters], Awaitable[dict[str, SearchResult]]]
type AdditionalSearch = Callable[
    [dict[str, SearchResult], CarSearchFilters],
    Awaitable[dict[str, SearchResult]],
]


@dataclass(frozen=True)
class PrepareOffer:
    """Расширяет поиск, сохраняя проверенный вариант при отказе площадок.

    :ivar search: Операция поиска объявлений.
    :ivar additional: Дополнительные варианты.
    """

    search: RunSearch
    additional: AdditionalSearch

    async def execute(
        self,
        filters: CarSearchFilters,
        selection: OfferSelection,
    ) -> PreparedOffer | None:
        """Проверяет обычную и дополнительную выдачу каждой попытки по порядку.

        :param filters: Условия поиска автомобиля.
        :param selection: Результат отбора.
        :returns: Подготовленное КП или None, если подходящий вариант не найден.
        """
        for attempt in offer_search_attempts(filters):
            try:
                results = await self.search(attempt)
            except OfferPreparationError:
                if selection.best is None:
                    raise
                log.warning("Площадки недоступны при расширении поиска, сохранено готовое КП")
                return selection.best
            if offer := await selection.try_results(results, attempt):
                return offer
            supplemental = await self.additional(results, attempt)
            if supplemental and (offer := await selection.try_results(supplemental, attempt)):
                return offer
        return selection.finish()
