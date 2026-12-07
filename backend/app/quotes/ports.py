"""Границы сценариев: хранилище само гарантирует транзакционную публикацию."""

from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from app.quotes.models import PreparedQuote, Quote, QuoteStage, VehicleInfo

ReportStage = Callable[[QuoteStage], Awaitable[None]]


class Quotes(Protocol):
    async def create(
        self, url: str, platform: str, *, manual_price_rub: Decimal | None = None
    ) -> Quote: ...
    async def get(self, quote_id: UUID) -> Quote | None: ...
    async def retry(self, quote_id: UUID) -> Quote | None: ...
    async def begin(self, quote_id: UUID, attempt: int) -> Quote | None: ...
    async def set_stage(self, quote_id: UUID, attempt: int, stage: QuoteStage) -> None: ...
    async def complete(
        self, quote_id: UUID, attempt: int, key: str, vehicle: VehicleInfo | None = None
    ) -> None: ...
    async def fail(self, quote_id: UUID, attempt: int, message: str, retry: bool) -> None: ...


class ListingProcessor(Protocol):
    async def prepare(
        self, url: str, platform: str, *, manual_price_rub: Decimal | None = None,
        report_stage: ReportStage | None = None,
    ) -> PreparedQuote: ...


class Files(Protocol):
    async def save(self, quote_id: UUID, attempt: int, content: bytes) -> str: ...
    async def read(self, key: str) -> bytes: ...


class Queue(Protocol):
    async def publish(self, quote_id: UUID, attempt: int) -> None: ...


class Cache(Protocol):
    async def get(self, key: str) -> bytes | None: ...
    async def set(self, key: str, value: bytes, ttl: int) -> None: ...
