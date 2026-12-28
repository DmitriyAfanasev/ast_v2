"""Денежные составляющие автоматического предложения АСТ."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from app.domain.markup import Markup


def exceeds_offer_limit(price: Decimal, budget: Decimal | None) -> bool:
    """Запрещает автоматическое КП при превышении бюджета на 15% и более, суммы в рублях."""
    return budget is not None and price >= budget * Decimal("1.15")


class VatStatus(StrEnum):
    """Описывает сведения о НДС в исходной цене объявления."""

    INCLUDED = "included"
    EXCLUDED = "excluded"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class OfferCalculation:
    """Сохраняет расчёт в рублях и фактически применённую ставку в долях единицы."""

    listing_price_rub: Decimal
    markup_rub: Decimal
    vat_status: VatStatus
    applied_vat_rate: Decimal | None
    added_vat_rub: Decimal
    total_rub: Decimal


def calculate_offer(
    purchase: Decimal,
    vat_status: VatStatus,
    vat_rate: Decimal,
    markup: Markup,
) -> OfferCalculation:
    """Рассчитывает цену КП, сохраняя неизвестный статус даже при добавлении НДС."""
    if not vat_rate.is_finite() or vat_rate < 0:
        raise ValueError("Ставка НДС должна быть конечной и неотрицательной")
    margin = markup.amount(purchase)
    subtotal = purchase + margin
    rate = None if vat_status == VatStatus.INCLUDED else vat_rate
    price = subtotal if rate is None else subtotal * (1 + rate)
    total = price.quantize(Decimal("0.01"))
    return OfferCalculation(
        listing_price_rub=purchase,
        markup_rub=margin,
        vat_status=vat_status,
        applied_vat_rate=rate,
        added_vat_rub=total - subtotal.quantize(Decimal("0.01")),
        total_rub=total,
    )
