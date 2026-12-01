"""Stable values shared by persistence, API contracts and business rules."""

from enum import StrEnum


class UserRole(StrEnum):
    MANAGER = "manager"
    SUPERVISOR = "supervisor"
    ADMIN = "admin"


class RequestStatus(StrEnum):
    NEW = "new"
    SEARCHING = "searching"
    IN_PROGRESS = "in_progress"
    PROPOSAL_SENT = "proposal_sent"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class SearchStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    RETRYING = "retrying"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"


class VerificationStatus(StrEnum):
    UNVERIFIED = "unverified"
    DEMONSTRATION = "demonstration"


class CalculationMode(StrEnum):
    ESTIMATE = "estimate"
    DETAILED = "detailed"
    SUMMARY = "summary"


class BuyerType(StrEnum):
    INDIVIDUAL = "individual"
    LEGAL_ENTITY = "legal_entity"


class PurchasePurpose(StrEnum):
    PERSONAL = "personal"
    LEASING = "leasing"


class ListingSort(StrEnum):
    NEWEST = "newest"
    BUDGET = "budget"
    YEAR = "year"
    MILEAGE = "mileage"
    PREFERENCES = "preferences"


class MessageLanguage(StrEnum):
    RU = "ru"
    EN = "en"
    DE = "de"
    KO = "ko"
