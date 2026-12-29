"""HTTP-схемы почты."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.domain.offer_calculation import OfferCalculation
from app.domain.seller_type import SellerType
from app.mail.models import FollowupStatus, MailDecision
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


class MailFollowupHistory(BaseModel):
    """Показывает ход сопровождения без служебных идентификаторов и заголовков."""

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


class MailComparedListing(BaseModel):
    """Показывает сотруднику цену и решение по конкретному объявлению."""

    vehicle: str
    source: str
    external_id: str
    title: str
    url: str | None
    price_rub: str | None
    offer_rub: str | None
    reason: str | None
    selected: bool


class MailComparison(BaseModel):
    """Возвращает размер выдачи и доступные решения по позициям заявки."""

    found: int = Field(ge=0)
    partial: bool
    listings: list[MailComparedListing]


class MailSearchParameter(BaseModel):
    """Показывает одно условие с единицей измерения."""

    label: str
    value: str


class MailVehicleParameters(BaseModel):
    """Объединяет условия поиска одного автомобиля."""

    vehicle: str
    fields: list[MailSearchParameter]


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
    extracted_parameters: list[MailVehicleParameters | None] | None = None
    search_conditions: list[MailVehicleParameters] = Field(default_factory=list)
    has_comparison: bool = False
    processing_started_at: datetime | None = None
    processing_finished_at: datetime | None = None
    search_started_at: datetime | None = None
    search_finished_at: datetime | None = None
    category: str | None
    sender: str | None
    manager_email: str | None = None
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
    followup: MailFollowupHistory | None = None


class MailHistoryResponse(BaseModel):
    """Содержит страницу истории писем и сводные счётчики."""

    items: list[MailHistoryItem]
    total: int
    requests: int
    sent: int
    needs_attention: int
    next_cursor: str | None
