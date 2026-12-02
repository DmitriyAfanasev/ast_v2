"""HTTP schemas for quotes."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.quotes.models import Status


class CreateQuote(BaseModel):
    url: str = Field(min_length=1, max_length=4096, description="Прямая HTTPS-ссылка на объявление")


class QuoteResponse(BaseModel):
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


class QuoteHistoryResponse(BaseModel):
    items: list[QuoteResponse]
    next_cursor: UUID | None
