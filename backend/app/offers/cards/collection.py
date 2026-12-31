"""Состояние карточек одной заявки."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field

from app.domain.generations import matches_generation
from app.domain.listing_data import is_out_of_stock
from app.domain.location import matches_listing_city
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_exclusions import SellerRules
from app.domain.vehicle_request import matches_model_year
from app.offers.batch_tasks import gather_batch
from app.offers.cards.loading import ExcludedDetail, LoadDetail
from app.offers.cards.rules import (
    OUT_OF_STOCK_REASON,
    outside_production_year,
    outside_publication_period,
    seller_exclusion_reason,
)
from app.offers.diagnostics.report import (
    OfferDiagnostics,
    describe_filter_rejection,
)
from app.offers.search.contracts import Provider, SearchResult


def _available_detail(
    detail: CarListing,
    filters: CarSearchFilters,
    diagnostics: OfferDiagnostics,
    excluded_sellers: SellerRules,
) -> bool:
    """Проверяет доступность загруженной карточки для текущей попытки поиска.

    :param detail: Подробная карточка.
    :param filters: Условия поиска автомобиля.
    :param diagnostics: Накопленные результаты и причины отсева.
    :param excluded_sellers: Правила исключения продавцов.
    :returns: True, если карточка доступна для отбора.
    """
    # Площадки подмешивают другие города. Сохраняем их для поиска по России.
    if filters.city and detail.city and not matches_listing_city(detail, filters.city):
        diagnostics.record_skip(
            detail,
            describe_filter_rejection(
                ["city"],
                listing_city=detail.city,
                requested_city=filters.city,
            ),
        )
        return False
    if is_out_of_stock(detail):
        diagnostics.observe(detail, reason=OUT_OF_STOCK_REASON)
    elif seller_reason := seller_exclusion_reason(detail, excluded_sellers):
        diagnostics.observe(detail, reason=seller_reason)
    elif outside_publication_period(detail, filters):
        diagnostics.observe(
            detail,
            reason="Объявление опубликовано раньше заданного периода.",
        )
    elif not matches_generation(detail, filters):
        diagnostics.observe(detail, reason=describe_filter_rejection(["generation_code"]))
    elif not matches_model_year(detail, filters):
        diagnostics.observe(detail, reason=describe_filter_rejection(["model_year"]))
    elif outside_production_year(detail, filters):
        diagnostics.record_skip(detail, "Год выпуска не соответствует заявке.")
        return False
    elif (
        detail.mileage_km is not None
        and filters.max_mileage_km is not None
        and detail.mileage_km > filters.max_mileage_km
    ):
        diagnostics.observe(detail, reason=describe_filter_rejection(["max_mileage_km"]))
    else:
        return True
    return False


@dataclass
class CardCollection:
    """Хранит карточки и их источники до завершения подбора по одному письму.

    :ivar load_detail: Загрузка подробной карточки.
    :ivar detail_batch: Пакет подробных карточек.
    :ivar originals: Исходные значения до нормализации.
    :ivar details: Подробные сведения об объявлениях.
    :ivar providers: Площадки текущего поиска.
    :ivar examined: Число рассмотренных вариантов.
    :ivar analyzed: Число проанализированных вариантов.
    :ivar attempted: Число попыток.
    :ivar load_failed: Число ошибок загрузки.
    """

    load_detail: LoadDetail
    detail_batch: Callable[[Provider], AbstractAsyncContextManager[None]]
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
        """Объединяет новые карточки и обновления из выдачи без повторной загрузки.

        :param results: Результаты обработки в исходном порядке.
        :param batch: Партия для совместной обработки.
        :param diagnostics: Накопленные результаты и причины отсева.
        :param refresh: Обновлять ли сохранённые данные.
        """
        names = {id(provider): name for name, (provider, _) in results.items()}
        selected: dict[str, list[CarListing]] = {name: [] for name in results}
        for provider, car in batch:
            selected[names[id(provider)]].append(car)
            self.attempted.add((car.source, car.external_id))
        limit = asyncio.Semaphore(3)
        loaded = await gather_batch(
            *(
                self.fetch(name, (provider, selected[name]), diagnostics, limit)
                for name, (provider, _) in results.items()
            ),
        )
        batches = dict(zip(results, loaded, strict=True))
        if refresh:
            for name, (_, listings) in results.items():
                batches[name].extend(
                    car
                    for car in listings
                    if car.source == name
                    and car.extra.get("details_fetched_at")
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
        """Читает уже отобранные карточки в пределах общего лимита параллелизма.

        :param name: Имя для поиска или отображения.
        :param result: Результат поиска на площадке.
        :param diagnostics: Накопленные результаты и причины отсева.
        :param limit: Ограничитель числа одновременных запросов.
        :returns: Карточки объявлений в порядке выдачи.
        """
        provider, listings = result
        if not listings:
            return []
        local = asyncio.Semaphore(1 if name in {"auto_ru", "avito"} else 2)

        async def fetch_one(listing: CarListing) -> CarListing | None:
            """Использует уже сверенную подробную карточку до финального обновления.

            :param listing: Карточка объявления.
            :returns: Карточка объявления, если есть, иначе None.
            """
            if (
                name == "drom"
                and listing.source == name
                and listing.extra.get("details_fetched_at")
            ):
                return listing
            async with local:
                detail = await self.load_detail(provider, listing, limit)
            if isinstance(detail, ExcludedDetail):
                diagnostics.observe(listing, reason=detail.reason)
                return None
            if detail is None:
                self.load_failed = True
                diagnostics.observe(listing, reason="Не удалось загрузить и сверить карточку.")
            return detail

        async with self.detail_batch(provider):
            loaded = await gather_batch(*(fetch_one(item) for item in listings))
        return [item for item in loaded if item is not None]

    def _replace(self, detail: CarListing) -> None:
        """Сбрасывает выводы по старой версии, включая причины пропуска при расширении.

        :param detail: Подробная карточка.
        """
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
        """Обновляет цены и признаки НДС до ранжирования, исключает сбои из сравнения.

        :param details: Подробные сведения об объявлениях.
        :param diagnostics: Накопленные результаты и причины отсева.
        :returns: Снимок цен для сравнения.
        """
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
            """Использует по одному браузерному контексту на источник за раз.

            :param batches: Партии для обработки.
            """
            for batch in batches.values():
                first = batch[0]
                provider = self.providers[first.source, first.external_id]
                width = 1 if first.source in {"auto_ru", "avito"} else 2
                async with self.detail_batch(provider):
                    for start in range(0, len(batch), width):
                        chunk = batch[start : start + width]
                        loaded = await gather_batch(
                            *(self.load_detail(provider, car, limit, fresh_only=True) for car in chunk)
                        )
                        for car, fresh in zip(chunk, loaded, strict=True):
                            if isinstance(fresh, ExcludedDetail):
                                diagnostics.observe(car, reason=fresh.reason)
                                continue
                            if fresh is None:
                                diagnostics.observe(
                                    car,
                                    reason="Не удалось повторно загрузить карточку.",
                                )
                                continue
                            self._replace(fresh)
                            confirmed.add((fresh.source, fresh.external_id))

        await gather_batch(*(refresh_source(group) for group in groups.values()))
        return confirmed

    def merge(
        self,
        results: dict[str, SearchResult],
        batches: dict[str, list[CarListing]],
    ) -> None:
        """Объединяет источники в порядке настройки независимо от времени ответа.

        :param results: Результаты обработки в исходном порядке.
        :param batches: Партии для обработки.
        """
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
        """Повторно допускает карточку при расширении периода, пробега или снятии пожеланий.

        :param filters: Условия поиска автомобиля.
        :param diagnostics: Накопленные результаты и причины отсева.
        :param excluded_sellers: Правила исключения продавцов.
        :returns: Карточки объявлений в порядке выдачи.
        """
        details = []
        for key, detail in self.details.items():
            if (*key, filters.sort_by_price) in self.examined:
                continue
            if _available_detail(detail, filters, diagnostics, excluded_sellers):
                details.append(detail)
        return details

    async def analyze(
        self,
        listing: CarListing,
        filters: CarSearchFilters,
        analyze_detail: Callable[[CarListing], Awaitable[CarListing]],
    ) -> CarListing:
        """Повторно использует разбор описания, сохраняя уточнённые год и пробег.

        :param listing: Карточка объявления.
        :param filters: Условия поиска автомобиля.
        :param analyze_detail: Анализ описания подробной карточки.
        :returns: Карточка автомобиля с данными источника.
        """
        key = (listing.source, listing.external_id)
        if key not in self.analyzed:
            self.details[key] = await analyze_detail(listing)
            self.analyzed.add(key)
        detail = self.details[key]
        if filters.city and not matches_listing_city(detail, filters.city):
            return detail
        if not outside_production_year(detail, filters) and (
            filters.max_mileage_km is None
            or detail.mileage_km is None
            or detail.mileage_km <= filters.max_mileage_km
        ):
            self.examined.add((*key, filters.sort_by_price))
        return detail
