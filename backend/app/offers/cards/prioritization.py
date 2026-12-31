"""Очередь проверки и границы стоимости партий."""

import logging
from collections.abc import Iterator, Sequence
from decimal import Decimal

from app.domain.listing_data import is_out_of_stock
from app.domain.location import matches_listing_city
from app.domain.markup import Markup
from app.domain.offer_calculation import VatStatus, exceeds_offer_limit
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_exclusions import SellerRules
from app.domain.vehicle_request import matches_model_year
from app.offers.cards.rules import (
    MAX_DETAIL_CANDIDATES,
    OUT_OF_STOCK_REASON,
    excluded_location,
    outside_production_year,
    seller_exclusion_reason,
)
from app.offers.diagnostics.report import (
    OfferDiagnostics,
    describe_filter_rejection,
)
from app.offers.models import OfferCandidate
from app.offers.search.contracts import Provider, SearchResult
from app.offers.selection.model_matching import matches_mercedes_diesel
from app.offers.selection.pricing import final_price
from app.offers.selection.ranking import score_listing
from app.offers.selection.vat import listing_vat

_NO_EXCLUSIONS = SellerRules()
_DEFAULT_MARKUP = Markup()
log = logging.getLogger("app.services.offer_cards")


def _eligible_summary(
    listing: CarListing,
    filters: CarSearchFilters,
    excluded_sellers: SellerRules,
    diagnostics: OfferDiagnostics,
) -> bool:
    """Записывает первичную причину отсева до загрузки полной карточки.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :param excluded_sellers: Правила исключения продавцов.
    :param diagnostics: Накопленные результаты и причины отсева.
    :returns: True, если краткая карточка прошла отбор.
    """
    if seller_reason := seller_exclusion_reason(listing, excluded_sellers):
        diagnostics.observe(listing, reason=seller_reason)
        return False
    if excluded_location(listing):
        diagnostics.observe(listing, reason="Местоположение исключено из подбора.")
        return False
    if is_out_of_stock(listing):
        diagnostics.observe(listing, reason=OUT_OF_STOCK_REASON)
        return False
    if outside_production_year(listing, filters):
        diagnostics.observe(
            listing,
            reason=f"Год выпуска {listing.year} не соответствует заявке.",
        )
        log.info(
            "Offer candidate source=%s id=%s url=%s rejected before details: "
            "year=%s requested=%s..%s",
            listing.source,
            listing.external_id,
            listing.source_url,
            listing.year,
            filters.year_from,
            filters.year_to,
        )
        return False
    if filters.vehicle_condition == "used" and listing.extra.get("vehicle_condition") == "new":
        diagnostics.observe(listing, reason=describe_filter_rejection(["vehicle_condition"]))
        return False
    if listing.currency != "RUB" or listing.price <= 0:
        diagnostics.record_skip(listing, "Нет положительной цены в рублях.")
        return False
    if exceeds_offer_limit(listing.price, filters.budget_rub):
        diagnostics.observe(listing, reason="Цена объявления выше бюджета на 15% или более.")
        return False
    return True


def prioritize_details(
    results: dict[str, SearchResult],
    filters: CarSearchFilters,
    diagnostics: OfferDiagnostics,
    excluded_sellers: SellerRules = _NO_EXCLUSIONS,
    *,
    vat: Decimal = Decimal(0),
    markup: Markup = _DEFAULT_MARKUP,
    excluded_keys: frozenset[tuple[str, str]] = frozenset(),
) -> list[tuple[Provider, CarListing]]:
    """Сортирует подходящую выдачу по модельному году и оценке цены КП.

    :param results: Результаты обработки в исходном порядке.
    :param filters: Условия поиска автомобиля.
    :param diagnostics: Накопленные результаты и причины отсева.
    :param excluded_sellers: Правила исключения продавцов.
    :param vat: Ставка НДС в долях единицы.
    :param markup: Правило расчёта наценки.
    :param excluded_keys: Ключи исключённых вариантов.
    :returns: Площадки и карточки в порядке приоритета.
    """
    available: dict[tuple[str, str], tuple[Provider, CarListing]] = {}
    for provider, listings in results.values():
        for listing in listings:
            diagnostics.observe(listing)
            key = listing.source, listing.external_id
            if key in excluded_keys or key in available:
                continue
            if not _eligible_summary(listing, filters, excluded_sellers, diagnostics):
                continue
            available[key] = provider, listing

    def priority(
        item: tuple[Provider, CarListing],
    ) -> tuple[bool, bool, bool, bool, Decimal, bool, str, str]:
        """Оставляет шанс уточнить НДС даже при предварительном превышении бюджета.

        :param item: Элемент текущей выборки.
        :returns: Ключ сортировки карточек по приоритету.
        """
        car = item[1]
        status = listing_vat(car)
        price = final_price(OfferCandidate(car, status, Decimal(0)), vat, markup)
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


def detail_batches(
    ranked: list[tuple[Provider, CarListing]],
    markup: Markup,
) -> Iterator[tuple[list[tuple[Provider, CarListing]], Decimal | None]]:
    """Даёт партии и нижнюю границу цены оставшихся машин при включённом НДС.

    :param ranked: Кандидаты по приоритету.
    :param markup: Правило расчёта наценки.
    :yields: Партии карточек с площадками и ценой оставшихся вариантов.
    """
    if not ranked:
        # При расширении условий проверяем уже загруженные карточки даже без новых.
        yield [], None
    for start in range(0, len(ranked), MAX_DETAIL_CANDIDATES):
        end = start + MAX_DETAIL_CANDIDATES
        lowest = min((car.price for _, car in ranked[end:]), default=None)
        yield ranked[start:end], None if lowest is None else lowest + markup.amount(lowest)


def analysis_batches(
    details: Sequence[CarListing | None],
    filters: CarSearchFilters,
    vat: Decimal,
    markup: Markup,
) -> Iterator[tuple[list[CarListing], Decimal | None]]:
    """Выдаёт пятёрки источников и минимальную цену ещё не разобранных карточек.

    :param details: Подробные сведения об объявлениях.
    :param filters: Условия поиска автомобиля.
    :param vat: Ставка НДС в долях единицы.
    :param markup: Правило расчёта наценки.
    :yields: Партии для анализа и ценовой ориентир остатка.
    """
    unique = {
        (listing.source, listing.external_id): listing
        for listing in details
        if listing is not None and not excluded_location(listing)
    }

    # Анализ описания не меняет цену объявления и исходные признаки НДС.
    prices = {
        key: final_price(OfferCandidate(car, listing_vat(car), Decimal(0)), vat, markup)
        for key, car in unique.items()
    }
    sources: dict[str, list[tuple[str, str]]] = {}

    def priority(key: tuple[str, str]) -> tuple[Decimal, bool, tuple[str, str]]:
        """При равной цене сначала проверяет карточки с подтверждёнными параметрами.

        :param key: Площадка и идентификатор объявления.
        :returns: Ключ упорядочивания кандидатов.
        """
        return prices[key], score_listing(unique[key], filters) is None, key

    for key in sorted(unique, key=priority):
        sources.setdefault(key[0], []).append(key)
    for offset in range(0, max(map(len, sources.values()), default=0), 5):
        keys = [key for group in sources.values() for key in group[offset : offset + 5]]
        keys.sort(key=priority)
        remaining = (
            prices[group[offset + 5]] for group in sources.values() if len(group) > offset + 5
        )
        yield [unique[key] for key in keys], min(remaining, default=None)
