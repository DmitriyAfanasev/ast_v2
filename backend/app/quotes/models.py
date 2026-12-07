"""Независимые от транспорта данные заявки на коммерческое предложение."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID


class Status(StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"


class QuoteStage(StrEnum):
    LOADING_LISTING = "loading_listing"
    ANALYZING_LISTING = "analyzing_listing"
    PREPARING_PHOTOS = "preparing_photos"
    CREATING_PDF = "creating_pdf"
    SAVING_PDF = "saving_pdf"


@dataclass(frozen=True)
class Quote:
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
    processing_stage: QuoteStage | None = None
    processing_started_at: datetime | None = None
    search_finished_at: datetime | None = None
    processing_finished_at: datetime | None = None


@dataclass(frozen=True)
class VehicleInfo:
    make: str
    model: str
    year: int | None = None


@dataclass(frozen=True)
class PreparedQuote:
    content: bytes
    vehicle: VehicleInfo | None = None


class QuoteError(Exception):
    """Безопасное для пользователя описание ожидаемой ошибки обработки."""

    def __init__(self, message: str, *, temporary: bool = False):
        super().__init__(message)
        self.temporary = temporary
