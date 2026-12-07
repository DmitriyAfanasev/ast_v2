"""Устойчивые значения, общие для хранения, контрактов API и бизнес-правил."""

from enum import StrEnum


class UserRole(StrEnum):
    """Перечисляет роли пользователей."""

    MANAGER = "manager"
    SUPERVISOR = "supervisor"
    ADMIN = "admin"


class RequestStatus(StrEnum):
    """Перечисляет состояния заявки клиента."""

    NEW = "new"
    SEARCHING = "searching"
    IN_PROGRESS = "in_progress"
    PROPOSAL_SENT = "proposal_sent"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class SearchStatus(StrEnum):
    """Перечисляет состояния поиска автомобилей."""

    PENDING = "pending"
    RUNNING = "running"
    RETRYING = "retrying"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"


class VerificationStatus(StrEnum):
    """Указывает, проверены ли данные объявления."""

    UNVERIFIED = "unverified"
    DEMONSTRATION = "demonstration"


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


class ListingSort(StrEnum):
    """Задаёт порядок выдачи объявлений."""

    NEWEST = "newest"
    BUDGET = "budget"
    YEAR = "year"
    MILEAGE = "mileage"
    PREFERENCES = "preferences"


class MessageLanguage(StrEnum):
    """Перечисляет поддерживаемые языки сообщений."""

    RU = "ru"
    EN = "en"
    DE = "de"
    KO = "ko"
