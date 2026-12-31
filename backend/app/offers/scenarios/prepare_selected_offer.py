"""Подготовка КП по объявлению, выбранному сотрудником."""

from collections.abc import Awaitable, Callable

from app.domain.listing_data import is_out_of_stock
from app.domain.schemas import CarListing
from app.domain.seller_exclusions import SellerRules
from app.offers.cards.rules import (
    OUT_OF_STOCK_REASON,
    excluded_location,
    seller_exclusion_reason,
)
from app.offers.contracts import NoPreparedOffer, PreparedOffer


async def prepare_selected(
    listing: CarListing,
    excluded_sellers: SellerRules,
    prepare: Callable[[CarListing], Awaitable[PreparedOffer | None]],
) -> PreparedOffer:
    """Проверяет доступность, цену и готовый документ без повторного поиска.

    :param listing: Карточка объявления.
    :param excluded_sellers: Правила исключения продавцов.
    :param prepare: Подготовка предложения.
    :returns: Подготовленное предложение.
    :raises NoPreparedOffer: Не осталось подходящих предложений.
    """
    if is_out_of_stock(listing):
        raise NoPreparedOffer(OUT_OF_STOCK_REASON)
    if seller_reason := seller_exclusion_reason(listing, excluded_sellers):
        raise NoPreparedOffer(seller_reason)
    if excluded_location(listing):
        raise NoPreparedOffer("Местоположение исключено из подбора.")
    if listing.demonstration or listing.currency != "RUB" or listing.price <= 0:
        raise NoPreparedOffer("Не удалось подтвердить цену автомобиля в рублях.")
    offer = await prepare(listing)
    if offer is None or not offer.pdf.startswith(b"%PDF-"):
        raise NoPreparedOffer("Не удалось подготовить PDF по выбранному объявлению.")
    return offer
