from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from app.domain.quote_contacts import QuoteContacts
from app.quotes.models import (
    Quote,
    QuoteBranding,
    QuoteStage,
    Status,
    VehicleInfo,
)


class MemoryQuotes:
    """Хранит одну заявку и историю постановки попыток в очередь."""

    def __init__(self) -> None:
        """Создаёт пустое хранилище."""
        self.item: Quote | None = None
        self.outbox: list[int] = []

    async def create(
        self,
        url: str,
        platform: str,
        user_id: UUID | None = None,
        *,
        manual_price_rub: Decimal | None = None,
        equipment: list[str] | None = None,
        branding: QuoteBranding = QuoteBranding.AST,
        include_company_details: bool = False,
        enforce_daily_limit: bool = False,
        contacts: QuoteContacts | None = None,
    ) -> Quote:
        """Создаёт заявку и первую попытку."""
        now = datetime.now(UTC)
        self.item = Quote(
            uuid4(),
            url,
            platform,
            Status.QUEUED,
            1,
            now,
            now,
            manual_price_rub=manual_price_rub,
            equipment=equipment,
            branding=branding,
            include_company_details=include_company_details,
            contacts=contacts,
        )
        self.outbox.append(1)
        return self.item

    async def owned_by(self, quote_id: UUID, user_id: UUID) -> bool:
        """Считает доступной единственную сохранённую заявку."""
        return bool(self.item and self.item.id == quote_id)

    async def get(self, quote_id: UUID) -> Quote | None:
        """Возвращает заявку по идентификатору."""
        return self.item if self.item and self.item.id == quote_id else None

    async def retry(self, quote_id: UUID, *, quota_user_id: UUID | None = None) -> Quote | None:
        """Ставит упавшую заявку в очередь повторно."""
        if self.item and self.item.id == quote_id and self.item.status == Status.FAILED:
            self.item = replace(
                self.item,
                status=Status.QUEUED,
                attempt=self.item.attempt + 1,
                error=None,
                processing_stage=None,
                processing_started_at=None,
                search_finished_at=None,
                processing_finished_at=None,
                photo_seconds=None,
            )
            self.outbox.append(self.item.attempt)
            return self.item
        return None

    async def begin(self, quote_id: UUID, attempt: int) -> Quote | None:
        """Начинает только актуальную попытку."""
        q = await self.get(quote_id)
        if q and q.attempt == attempt and q.status in (Status.QUEUED, Status.PROCESSING):
            self.item = replace(
                q,
                status=Status.PROCESSING,
                processing_stage=QuoteStage.LOADING_LISTING,
                photo_seconds=None,
                search_finished_at=None,
                processing_started_at=q.processing_started_at or datetime.now(UTC),
            )
            return self.item
        return None

    async def set_stage(
        self,
        quote_id: UUID,
        attempt: int,
        stage: QuoteStage,
        vehicle: VehicleInfo | None = None,
        photo_seconds: int | None = None,
    ) -> None:
        """Запоминает этап активной попытки."""
        q = await self.get(quote_id)
        if q and q.attempt == attempt and q.status == Status.PROCESSING:
            self.item = replace(
                q,
                processing_stage=stage,
                vehicle_make=vehicle.make if vehicle else q.vehicle_make,
                vehicle_model=vehicle.model if vehicle else q.vehicle_model,
                vehicle_year=vehicle.year if vehicle else q.vehicle_year,
                photo_seconds=photo_seconds if photo_seconds is not None else q.photo_seconds,
                search_finished_at=(
                    q.search_finished_at or datetime.now(UTC)
                    if stage == QuoteStage.PREPARING_PHOTOS
                    else q.search_finished_at
                ),
            )

    async def complete(
        self,
        quote_id: UUID,
        attempt: int,
        key: str,
        vehicle: VehicleInfo | None = None,
    ) -> None:
        """Сохраняет результат успешной обработки."""
        assert self.item is not None
        self.item = replace(
            self.item,
            status=Status.READY,
            result_key=key,
            processing_finished_at=datetime.now(UTC),
            vehicle_make=vehicle.make if vehicle else None,
            vehicle_model=vehicle.model if vehicle else None,
            vehicle_year=vehicle.year if vehicle else None,
        )

    async def fail(
        self,
        quote_id: UUID,
        attempt: int,
        message: str,
        retry: bool,
    ) -> None:
        """Завершает попытку и при необходимости ставит следующую в очередь."""
        assert self.item is not None
        self.item = replace(
            self.item,
            status=Status.QUEUED if retry else Status.FAILED,
            attempt=attempt + int(retry),
            error=message,
            processing_stage=None if retry else self.item.processing_stage,
            processing_started_at=None if retry else self.item.processing_started_at,
            search_finished_at=None if retry else self.item.search_finished_at or datetime.now(UTC),
            photo_seconds=None if retry else self.item.photo_seconds,
            processing_finished_at=None if retry else datetime.now(UTC),
        )
        if retry:
            self.outbox.append(self.item.attempt)
