"""Устойчивые значения, общие для хранения, контрактов API и бизнес-правил."""

from enum import StrEnum


class CalculationMode(StrEnum):
    """Задаёт детализацию расчёта стоимости.

    :cvar ESTIMATE: Оценочная стоимость.
    :cvar DETAILED: Подробное представление.
    :cvar SUMMARY: Сводное представление.
    """

    ESTIMATE = "estimate"
    DETAILED = "detailed"
    SUMMARY = "summary"


class BuyerType(StrEnum):
    """Различает физическое и юридическое лицо.

    :cvar INDIVIDUAL: Физическое лицо.
    :cvar LEGAL_ENTITY: Юридическое лицо.
    """

    INDIVIDUAL = "individual"
    LEGAL_ENTITY = "legal_entity"


class PurchasePurpose(StrEnum):
    """Различает личную покупку и лизинг.

    :cvar PERSONAL: Личное использование.
    :cvar LEASING: Приобретение в лизинг.
    """

    PERSONAL = "personal"
    LEASING = "leasing"
