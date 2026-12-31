"""Данные кандидата на подготовку КП."""

from dataclasses import dataclass
from decimal import Decimal

from app.domain.offer_calculation import VatStatus
from app.domain.schemas import CarListing


@dataclass(frozen=True)
class OfferCandidate:
    """Содержит карточку, статус НДС и оценку совпадения.

    :ivar listing: Карточка объявления.
    :ivar vat: Статус включения НДС в цену.
    :ivar score: Оценка соответствия.
    """

    listing: CarListing
    vat: VatStatus
    score: Decimal
