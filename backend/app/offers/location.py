"""Подтверждение расположения автомобиля по оригинальной карточке перед подготовкой КП."""

from collections.abc import Awaitable, Callable

from app.domain.city import parse_city
from app.domain.errors import InvalidListing, ListingExcluded
from app.domain.location import AVITO_ADDRESS_FIELD, is_excluded_location, matches_city
from app.domain.schemas import CarListing
from app.domain.seller_type import SELLER_TYPE_FIELD, combine_seller_types, seller_type
from app.offers.cards.rules import listing_key
from app.offers.search.contracts import ProviderUnavailable

type ReadAvitoListing = Callable[[str], Awaitable[CarListing]]

_UNCONFIRMED = "Не удалось подтвердить адрес автомобиля в карточке Авито."
_ADDRESS_PLACEHOLDERS = {"адрес скрыт", "адрес не указан", "показать на карте", "россия"}


async def confirm_offer_location(
    listing: CarListing,
    requested_city: str | None,
    read_avito: ReadAvitoListing | None,
) -> CarListing:
    """Сверяет адрес и дополняет оснащение опциями только из того же объявления Авито.

    :param listing: Карточка объявления.
    :param requested_city: Город из заявки.
    :param read_avito: Загрузка оригинальной карточки Авито.
    :returns: Карточка автомобиля с данными источника.
    :raises ListingExcluded: Объявление исключено из подбора.
    """
    key = listing_key(listing.source_url)
    if listing.source not in {"avito", "avtonika"} and (not key or key[0] != "avito"):
        return listing
    if not listing.source_url or not key or key[0] != "avito":
        raise ListingExcluded(_UNCONFIRMED)
    original = listing
    if listing.source != "avito":
        if read_avito is None:
            raise ListingExcluded(_UNCONFIRMED)
        try:
            original = await read_avito(listing.source_url)
        except (InvalidListing, ProviderUnavailable, TimeoutError) as exc:
            raise ListingExcluded(_UNCONFIRMED) from exc
    if original.source != "avito" or original.external_id != key[1]:
        raise ListingExcluded(_UNCONFIRMED)
    address = original.extra.get(AVITO_ADDRESS_FIELD)
    city = parse_city(address)
    if not isinstance(address, str) or not city or city.casefold() in _ADDRESS_PLACEHOLDERS:
        raise ListingExcluded(_UNCONFIRMED)
    if is_excluded_location(address) or is_excluded_location(city):
        raise ListingExcluded("Местоположение в карточке Авито исключено из подбора.")
    if requested_city and not matches_city(city, requested_city, address=address):
        raise ListingExcluded("Город в карточке Авито не соответствует заявке.")
    return _confirmed_listing(listing, original, city)


def _confirmed_listing(listing: CarListing, original: CarListing, city: str) -> CarListing:
    """Объединяет проверенные данные продавца и оснащения одного объявления.

    :param listing: Карточка объявления.
    :param original: Исходные данные до преобразования.
    :param city: Населённый пункт поиска.
    :returns: Карточка автомобиля с данными источника.
    """
    extra = listing.extra.copy()
    kind = combine_seller_types(seller_type(listing), seller_type(original))
    if kind is not None:
        extra[SELLER_TYPE_FIELD] = kind.value
    equipment = list(dict.fromkeys([*listing.equipment, *original.equipment]))
    return listing.model_copy(update={"city": city, "extra": extra, "equipment": equipment})
