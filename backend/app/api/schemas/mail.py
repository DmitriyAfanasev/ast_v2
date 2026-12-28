"""HTTP-схемы почты."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.domain.offer_calculation import OfferCalculation
from app.domain.seller_type import SellerType
from app.mail.models import MailDecision
from app.mail.review import ListingPick, OfferBatch, ReviewGroup
from app.services.offer_progress import OfferStage, ProviderProgress


class MailCancelRequest(BaseModel):
    """Содержит идентификатор письма для отмены поиска."""

    message_id: str = Field(min_length=1, max_length=1000)


class MailCancelResponse(BaseModel):
    """Подтверждает снятие заявки с обработки."""

    status: Literal["cancelled"] = "cancelled"


class MailDecisionRequest(BaseModel):
    """Содержит идентификатор письма и выбранный оператором тип."""

    message_id: str = Field(min_length=1, max_length=1000)
    category: MailDecision


class MailDecisionResponse(BaseModel):
    """Подтверждает постановку в очередь или присвоение статуса «Не заявка»."""

    status: Literal["pending_processing", "ignored_other"]


class MailListingChoiceRequest(BaseModel):
    """Связывает конкретное объявление с исходной почтовой заявкой."""

    message_id: str = Field(min_length=1, max_length=1000)
    listing_url: str = Field(min_length=1, max_length=4096)


class MailPreviewRequest(BaseModel):
    """Выбранные карточки для расчёта без отправки клиенту."""

    message_id: str = Field(min_length=1, max_length=1000)
    picks: list[ListingPick] = Field(min_length=1)


class MailConfirmRequest(BaseModel):
    """Подтверждение отправки конкретной версии расчёта."""

    message_id: str = Field(min_length=1, max_length=1000)
    preview_id: UUID


class MailListingChoiceResponse(BaseModel):
    """Подтверждает постановку выбранного объявления в очередь подготовки КП."""

    status: Literal["pending_processing"] = "pending_processing"


class MailRetryRequest(BaseModel):
    """Содержит идентификатор письма для повторной обработки."""

    message_id: str = Field(min_length=1, max_length=1000)


class MailRetryResponse(BaseModel):
    """Сообщает статус повторной обработки письма."""

    status: str


class ProviderSearchResult(BaseModel):
    """Результат одной площадки с учётом всех этапов подбора."""

    count: int | None = Field(ge=0)
    failure: str | None


class MailHistoryItem(BaseModel):
    """Описывает одно письмо в истории обработки."""

    message_id: str
    uid: int
    status: str
    processing_error: str | None = None
    review_groups: list[ReviewGroup] = Field(default_factory=list)
    manual_preview: OfferBatch | None = None
    processing_stage: OfferStage | None = None
    search_providers: ProviderProgress | None = None
    search_results: dict[str, ProviderSearchResult] | None = None
    processing_started_at: datetime | None = None
    processing_finished_at: datetime | None = None
    search_started_at: datetime | None = None
    search_finished_at: datetime | None = None
    category: str | None
    sender: str | None
    subject: str | None
    request_text: str | None
    response_text: str | None
    response_has_pdf: bool | None
    listing_url: str | None
    seller_type: SellerType | None = None
    calculation: OfferCalculation | None = None
    received_at: datetime | None
    received_at_source: str | None
    sent_at: datetime | None
    outgoing_state: str | None


class MailHistoryResponse(BaseModel):
    """Содержит страницу истории писем и сводные счётчики."""

    items: list[MailHistoryItem]
    total: int
    requests: int
    sent: int
    needs_attention: int
    next_cursor: str | None
