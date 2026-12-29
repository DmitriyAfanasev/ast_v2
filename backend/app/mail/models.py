"""Результаты операций личного кабинета с почтовыми заявками."""

from datetime import datetime
from enum import StrEnum
from typing import Literal, TypedDict

from app.domain.offer_calculation import OfferCalculation
from app.domain.seller_type import SellerType
from app.mail.review import OfferBatch, ReviewGroup
from app.mail.search_parameters import VehicleParameters
from app.services.offer_progress import ProviderResults

MailHistoryStatus = Literal[
    "all",
    "ignored_other",
    "classification_uncertain",
    "pending_processing",
    "processing",
    "queued",
    "sent",
    "processing_error",
    "no_offer",
]

NO_OFFER_STATUS = "no_offer"
RESEND_UNCONFIRMED = "После повторной отправки ответ не найден. Проверьте доставку вручную."


class MailDecision(StrEnum):
    """Определяет ручной выбор типа обращения до запуска поиска."""

    REQUEST = "request"
    OTHER = "other"


class MailRetryResult(StrEnum):
    """Описывает итог попытки поставить почтовую заявку в очередь."""

    QUEUED = "queued"
    NOT_FOUND = "not_found"
    MAILBOX_CHANGED = "mailbox_changed"
    MAILBOX_UNAVAILABLE = "mailbox_unavailable"
    NOT_RETRYABLE = "not_retryable"


class FollowupStatus(StrEnum):
    """Состояние сопровождения отправленного КП в истории почты."""

    WAITING = "waiting"
    FIRST = "first"
    SECOND = "second"
    ANSWERED = "answered"
    REPLACEMENT = "replacement"
    CORRECTION = "correction"
    STOPPED = "stopped"
    ERROR = "error"


type FollowupFilter = FollowupStatus | Literal["all", "unanswered"]


class FollowupHistory(TypedDict):
    """Подтверждённые события и план по одной почтовой заявке."""

    status: FollowupStatus
    first_at: datetime | None
    second_at: datetime | None
    answer_at: datetime | None
    replacement_at: datetime | None
    answer: str | None
    next_at: datetime | None
    stopped_at: datetime | None
    stop_reason: str | None
    error: str | None
    error_at: datetime | None


class MailHistoryEntry(TypedDict):
    """Содержит данные одной почтовой заявки для истории."""

    message_id: str
    uid: int
    status: str
    processing_error: str | None
    review_groups: list[ReviewGroup]
    manual_preview: OfferBatch | None
    processing_stage: str | None
    search_providers: dict[str, str] | None
    search_results: ProviderResults | None
    extracted_parameters: list[VehicleParameters | None] | None
    search_conditions: list[VehicleParameters]
    has_comparison: bool
    processing_started_at: datetime | None
    processing_finished_at: datetime | None
    search_started_at: datetime | None
    search_finished_at: datetime | None
    category: str | None
    sender: str | None
    manager_email: str | None
    subject: str | None
    request_text: str | None
    response_text: str | None
    response_has_pdf: bool | None
    listing_url: str | None
    seller_type: SellerType | None
    calculation: OfferCalculation | None
    received_at: datetime | None
    received_at_source: str | None
    sent_at: datetime | None
    outgoing_state: str | None
    followup: FollowupHistory | None


class MailHistoryPage(TypedDict):
    """Содержит страницу истории, курсор и счётчики за выбранный период."""

    items: list[MailHistoryEntry]
    total: int
    requests: int
    sent: int
    needs_attention: int
    next_cursor: str | None
