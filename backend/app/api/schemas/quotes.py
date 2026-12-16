"""HTTP-схемы заявок на КП."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Self
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.api.schemas.quote_contacts import QuoteContactsFields
from app.quotes.models import QuoteBranding, QuoteStage, Status


class CreateQuote(BaseModel):
    """Содержит ссылку, цену, оснащение и контакты для новой заявки."""

    url: str = Field(min_length=1, max_length=4096, description="Прямая HTTPS-ссылка на объявление")
    manual_price_rub: Decimal | None = Field(
        default=None,
        gt=0,
        max_digits=12,
        decimal_places=2,
        allow_inf_nan=False,
        description="Итоговая цена в рублях без автоматического расчёта",
    )

    branding: QuoteBranding = QuoteBranding.AST
    include_company_details: bool = Field(
        default=False,
        strict=True,
        description="Добавить вторую страницу с реквизитами ООО «АСТ» к фирменному КП",
    )
    equipment: list[
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
    ] = Field(default_factory=list, max_length=100)
    contacts: QuoteContactsFields | None = None

    @model_validator(mode="after")
    def validate_company_details(self) -> Self:
        """Исключает раскрытие реквизитов АСТ в обезличенном предложении."""
        if self.include_company_details and self.branding == QuoteBranding.ANONYMOUS:
            raise ValueError("Реквизиты АСТ доступны только для фирменного КП")
        return self


class QuoteResponse(BaseModel):
    """Описывает состояние заявки и сведения о подготовленном автомобиле."""

    id: UUID
    url: str
    platform: str
    status: Status
    attempt: int
    created_at: datetime
    updated_at: datetime
    error: str | None
    result_key: str | None
    vehicle_make: str | None = None
    vehicle_model: str | None = None
    vehicle_year: int | None = None
    manual_price_rub: Decimal | None = None
    branding: QuoteBranding = QuoteBranding.AST
    include_company_details: bool = False
    processing_stage: QuoteStage | None = None
    processing_started_at: datetime | None = None
    search_finished_at: datetime | None = None
    processing_finished_at: datetime | None = None


class QuoteHistoryResponse(BaseModel):
    """Содержит страницу заявок и курсор продолжения."""

    items: list[QuoteResponse]
    next_cursor: UUID | None


class QuoteQuotaResponse(BaseModel):
    """Сообщает дневной лимит и остаток запросов на формирование КП."""

    limit: int
    remaining: int


class QuoteEquipmentWarnings(BaseModel):
    """Содержит число пунктов оснащения в проверенных PDF и список пустых КП."""

    missing_ids: list[UUID]
    counts: dict[UUID, int]


class QuoteEquipment(BaseModel):
    """Содержит список оснащения и версию редактируемого PDF."""

    equipment: list[str]
    version: str = Field(pattern=r"^[0-9a-f]{64}$")


class UpdateQuoteEquipment(QuoteEquipment):
    """Ограничивает число и длину записей при сохранении оснащения."""

    equipment: list[
        Annotated[
            str,
            StringConstraints(
                strip_whitespace=True, min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$"
            ),
        ]
    ] = Field(max_length=16)
