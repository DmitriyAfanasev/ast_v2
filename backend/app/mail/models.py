"""Результаты операций личного кабинета с почтовыми заявками."""

from datetime import datetime
from enum import StrEnum
from typing import Literal, TypedDict

from app.domain.offer_calculation import OfferCalculation
from app.domain.seller_type import SellerType
from app.mail.review import OfferBatch, ReviewGroup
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
    processing_started_at: datetime | None
    processing_finished_at: datetime | None
    search_started_at: datetime | None
    search_finished_at: datetime | None
    category: str | None
    sender: str | None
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


class MailHistoryPage(TypedDict):
    """Содержит страницу истории, курсор и счётчики за выбранный период."""

    items: list[MailHistoryEntry]
    total: int
    requests: int
    sent: int
    needs_attention: int
    next_cursor: str | None
