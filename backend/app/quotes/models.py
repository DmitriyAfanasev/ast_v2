"""Независимые от транспорта данные заявки на коммерческое предложение."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from app.domain.quote_contacts import QuoteContacts


class Status(StrEnum):
    """Описывает состояние заявки."""

    QUEUED = "queued"
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"


class QuoteBranding(StrEnum):
    """Определяет оформление предложения."""

    AST = "ast"
    ANONYMOUS = "anonymous"


class QuoteStage(StrEnum):
    """Описывает этап обработки заявки."""

    LOADING_LISTING = "loading_listing"
    ANALYZING_LISTING = "analyzing_listing"
    PREPARING_PHOTOS = "preparing_photos"
    CREATING_PDF = "creating_pdf"
    SAVING_PDF = "saving_pdf"


@dataclass(frozen=True)
class Quote:
    """Содержит независимое от транспорта состояние заявки."""

    id: UUID
    url: str
    platform: str
    status: Status
    attempt: int
    created_at: datetime
    updated_at: datetime
    error: str | None = None
    result_key: str | None = None
    vehicle_make: str | None = None
    vehicle_model: str | None = None
    vehicle_year: int | None = None
    manual_price_rub: Decimal | None = None
    equipment: list[str] | None = None
    branding: QuoteBranding = QuoteBranding.AST
    processing_stage: QuoteStage | None = None
    processing_started_at: datetime | None = None
    search_finished_at: datetime | None = None
    processing_finished_at: datetime | None = None
    contacts: QuoteContacts | None = None
    include_company_details: bool = False


@dataclass(frozen=True)
class VehicleInfo:
    """Содержит марку, модель и год выбранного автомобиля."""

    make: str
    model: str
    year: int | None = None


@dataclass(frozen=True)
class PreparedQuote:
    """Содержит PDF предложения и сведения об автомобиле."""

    content: bytes
    vehicle: VehicleInfo | None = None


class QuoteError(Exception):
    """Безопасное для пользователя описание ожидаемой ошибки обработки."""

    def __init__(self, message: str, *, temporary: bool = False) -> None:
        """Сохраняет безопасное сообщение и признак временной ошибки."""
        super().__init__(message)
        self.temporary = temporary


class EquipmentVersionConflict(Exception):
    """Сообщает, что PDF изменился после открытия редактора."""
