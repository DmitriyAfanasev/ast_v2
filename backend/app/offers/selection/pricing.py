"""Сравнение кандидатов по итоговой цене КП."""

from decimal import Decimal

from app.domain.markup import Markup
from app.domain.offer_calculation import calculate_offer
from app.offers.models import OfferCandidate


def final_price(candidate: OfferCandidate, vat_rate: Decimal, markup: Markup) -> Decimal:
    """Прибавляет наценку в рублях и начисляет НДС на сумму, если он ещё не включён в цену.

    :param candidate: Кандидат для подготовки КП.
    :param vat_rate: Ставка НДС в долях единицы.
    :param markup: Правило расчёта наценки.
    :returns: Итоговая цена в рублях.
    """
    return calculate_offer(candidate.listing.price, candidate.vat, vat_rate, markup).total_rub


def select_candidate(
    candidates: list[OfferCandidate],
    *,
    vat_rate: Decimal,
    markup: Markup,
) -> OfferCandidate | None:
    """Выбирает минимальную цену КП, при равенстве учитывает оценку совпадения.

    :param candidates: Кандидаты текущего этапа.
    :param vat_rate: Ставка НДС в долях единицы.
    :param markup: Правило расчёта наценки.
    :returns: Кандидат для подготовки КП, если есть, иначе None.
    """
    eligible = [
        item for item in candidates if item.listing.currency == "RUB" and item.score.is_finite()
    ]
    return min(
        eligible,
        key=lambda item: (
            final_price(item, vat_rate, markup),
            -item.score,
            item.listing.source,
            item.listing.external_id,
        ),
        default=None,
    )
