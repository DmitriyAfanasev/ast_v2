"""Наценка АСТ для автоматических коммерческих предложений."""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal


@dataclass(frozen=True)
class Markup:
    """Задаёт минимум в рублях и долю закупочной цены до начисления НДС.

    :ivar minimum: Нижняя граница значения.
    :ivar rate: Ставка расчёта.
    """

    minimum: Decimal = Decimal(300_000)
    rate: Decimal = Decimal("0.03")

    def __post_init__(self) -> None:
        """Отклоняет отрицательные и неконечные параметры расчёта.

        :raises ValueError: Параметры наценки должны быть конечными и неотрицательными.
        """
        if any(not value.is_finite() or value < 0 for value in (self.minimum, self.rate)):
            raise ValueError("Параметры наценки должны быть конечными и неотрицательными")

    def amount(self, purchase: Decimal) -> Decimal:
        """Возвращает большую из двух наценок в рублях с округлением до копеек.

        :param purchase: Стоимость покупки.
        :returns: Числовое значение для расчёта.
        """
        return max(self.minimum, purchase * self.rate).quantize(Decimal("0.01"), ROUND_HALF_UP)
