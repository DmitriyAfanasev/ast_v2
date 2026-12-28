"""Определение типа продавца по отдельным полям карточки объявления."""

import re
from enum import StrEnum

from app.domain.schemas import CarListing
from app.domain.seller_exclusions import SELLER_NAME_FIELD

SELLER_TYPE_FIELD = "seller_type"


class SellerType(StrEnum):
    """Категории продавцов для внутреннего учёта, независимые от режима НДС."""

    OFFICIAL_DEALER = "official_dealer"
    BUSINESS = "business"
    INDIVIDUAL = "individual"
    UNKNOWN = "unknown"


def combine_seller_types(*signals: SellerType | None) -> SellerType | None:
    """Уточняет тип компании по метке дилера, сохраняя конфликт отдельно от отсутствия данных."""
    kinds = {kind for kind in signals if kind is not None}
    if not kinds:
        return None
    if SellerType.OFFICIAL_DEALER in kinds:
        kinds.discard(SellerType.BUSINESS)
    return kinds.pop() if len(kinds) == 1 else SellerType.UNKNOWN


def has_legal_form(name: str) -> bool:
    """Распознаёт явную правовую форму в начале публичного названия продавца."""
    return re.match(r"^\s*(?:ООО|АО|ПАО|ЗАО|ОАО|ИП)\b", name, re.I) is not None


def seller_type(listing: CarListing) -> SellerType | None:
    """Учитывает категорию площадки и явную правовую форму в названии продавца."""
    value = listing.extra.get(SELLER_TYPE_FIELD)
    kind = SellerType(value) if isinstance(value, str) and value in SellerType else None
    name = listing.extra.get(SELLER_NAME_FIELD)
    if isinstance(name, str) and has_legal_form(name):
        return combine_seller_types(kind, SellerType.BUSINESS)
    return kind
