"""Устойчивые значения, общие для хранения, контрактов API и бизнес-правил."""

from enum import StrEnum


class UserRole(StrEnum):
    """Перечисляет роли пользователей."""

    MANAGER = "manager"
    SUPERVISOR = "supervisor"
    ADMIN = "admin"


class CalculationMode(StrEnum):
    """Задаёт детализацию расчёта стоимости."""

    ESTIMATE = "estimate"
    DETAILED = "detailed"
    SUMMARY = "summary"


class BuyerType(StrEnum):
    """Различает физическое и юридическое лицо."""

    INDIVIDUAL = "individual"
    LEGAL_ENTITY = "legal_entity"


class PurchasePurpose(StrEnum):
    """Различает личную покупку и лизинг."""

    PERSONAL = "personal"
    LEASING = "leasing"
