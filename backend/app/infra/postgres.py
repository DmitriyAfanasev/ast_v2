"""Заявки и outbox изменяются в одной транзакции PostgreSQL."""

from decimal import Decimal
from uuid import UUID, uuid4

import asyncpg
from sqlalchemy import func, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.infra.database import engine_from_pool
from app.infra.models import QuoteOutbox, QuoteOwner, QuoteRecord, QuoteVehicle
from app.quotes.models import Quote, Status, VehicleInfo


class PostgresQuotes:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool
        self.engine = engine_from_pool(pool)

    @staticmethod
    def to_quote(record: QuoteRecord, vehicle: QuoteVehicle | None = None) -> Quote:
        return Quote(
            id=record.id,
            url=record.url,
            platform=record.platform,
            status=Status(record.status),
            attempt=record.attempt,
            error=record.error,
            result_key=record.result_key,
            created_at=record.created_at,
            updated_at=record.updated_at,
            vehicle_make=vehicle.make if vehicle else None,
            vehicle_model=vehicle.model if vehicle else None,
            vehicle_year=vehicle.year if vehicle else None,
            manual_price_rub=record.manual_price_rub,
        )

    async def create(
        self, url: str, platform: str, user_id: UUID | None = None, *,
        manual_price_rub: Decimal | None = None,
    ) -> Quote:
        async with AsyncSession(self.engine, expire_on_commit=False) as db, db.begin():
            record = QuoteRecord(
                id=uuid4(), url=url, platform=platform, status="queued", attempt=1,
                manual_price_rub=manual_price_rub,
            )
            db.add(record)
            await db.flush()
            db.add(QuoteOutbox(quote_id=record.id, attempt=1))
            if user_id is not None:
                db.add(QuoteOwner(quote_id=record.id, user_id=user_id))
            return self.to_quote(record)

    async def owned_by(self, quote_id: UUID, user_id: UUID) -> bool:
        async with AsyncSession(self.engine) as db:
            return bool(
                await db.scalar(
                    select(QuoteOwner.quote_id).where(
                        QuoteOwner.quote_id == quote_id, QuoteOwner.user_id == user_id
                    )
                )
            )

    async def list_for_user(
        self, user_id: UUID, limit: int, before: UUID | None = None
    ) -> list[Quote]:
        query = (
            select(QuoteRecord, QuoteVehicle)
            .join(QuoteOwner, QuoteOwner.quote_id == QuoteRecord.id)
            .outerjoin(QuoteVehicle, QuoteVehicle.quote_id == QuoteRecord.id)
            .where(QuoteOwner.user_id == user_id)
        )
        if before is not None:
            anchor = aliased(QuoteRecord)
            owner = aliased(QuoteOwner)
            cursor = (
                select(anchor.created_at, anchor.id)
                .join(owner, owner.quote_id == anchor.id)
                .where(anchor.id == before, owner.user_id == user_id)
                .scalar_subquery()
            )
            query = query.where(tuple_(QuoteRecord.created_at, QuoteRecord.id) < cursor)
        query = query.order_by(QuoteRecord.created_at.desc(), QuoteRecord.id.desc()).limit(limit)
        async with AsyncSession(self.engine) as db:
            return [
                self.to_quote(record, vehicle)
                for record, vehicle in (await db.execute(query)).all()
            ]

    async def get_many_for_user(self, user_id: UUID, quote_ids: list[UUID]) -> list[Quote]:
        query = (
            select(QuoteRecord, QuoteVehicle)
            .join(QuoteOwner, QuoteOwner.quote_id == QuoteRecord.id)
            .outerjoin(QuoteVehicle, QuoteVehicle.quote_id == QuoteRecord.id)
            .where(QuoteOwner.user_id == user_id, QuoteRecord.id.in_(quote_ids))
        )
        async with AsyncSession(self.engine) as db:
            return [
                self.to_quote(record, vehicle)
                for record, vehicle in (await db.execute(query)).all()
            ]

    async def get(self, quote_id: UUID) -> Quote | None:
        async with AsyncSession(self.engine) as db:
            row = (
                await db.execute(
                    select(QuoteRecord, QuoteVehicle)
                    .outerjoin(QuoteVehicle, QuoteVehicle.quote_id == QuoteRecord.id)
                    .where(QuoteRecord.id == quote_id)
                )
            ).first()
            return self.to_quote(*row) if row else None

    async def retry(self, quote_id: UUID) -> Quote | None:
        async with AsyncSession(self.engine, expire_on_commit=False) as db, db.begin():
            record = await db.scalar(
                update(QuoteRecord)
                .where(QuoteRecord.id == quote_id, QuoteRecord.status == "failed")
                .values(
                    status="queued",
                    attempt=QuoteRecord.attempt + 1,
                    error=None,
                    updated_at=func.now(),
                )
                .returning(QuoteRecord)
            )
            if record:
                db.add(QuoteOutbox(quote_id=record.id, attempt=record.attempt))
                return self.to_quote(record)
            return None

    async def begin(self, quote_id: UUID, attempt: int) -> Quote | None:
        async with AsyncSession(self.engine, expire_on_commit=False) as db, db.begin():
            record = await db.scalar(
                update(QuoteRecord)
                .where(
                    QuoteRecord.id == quote_id,
                    QuoteRecord.attempt == attempt,
                    QuoteRecord.status.in_(["queued", "processing"]),
                )
                .values(status="processing", updated_at=func.now())
                .returning(QuoteRecord)
            )
            return self.to_quote(record) if record else None

    async def complete(
        self, quote_id: UUID, attempt: int, key: str, vehicle: VehicleInfo | None = None
    ) -> None:
        async with AsyncSession(self.engine) as db, db.begin():
            changed = await db.scalar(
                update(QuoteRecord)
                .where(
                    QuoteRecord.id == quote_id,
                    QuoteRecord.attempt == attempt,
                    QuoteRecord.status == "processing",
                )
                .values(status="ready", result_key=key, error=None, updated_at=func.now())
                .returning(QuoteRecord.id)
            )
            if changed and vehicle is not None:
                statement = insert(QuoteVehicle).values(
                    quote_id=quote_id, make=vehicle.make, model=vehicle.model, year=vehicle.year
                )
                await db.execute(
                    statement.on_conflict_do_update(
                        index_elements=[QuoteVehicle.quote_id],
                        set_={
                            "make": statement.excluded.make,
                            "model": statement.excluded.model,
                            "year": statement.excluded.year,
                        },
                    )
                )

    async def fail(self, quote_id: UUID, attempt: int, message: str, retry: bool) -> None:
        async with AsyncSession(self.engine) as db, db.begin():
            record = await db.scalar(
                update(QuoteRecord)
                .where(
                    QuoteRecord.id == quote_id,
                    QuoteRecord.attempt == attempt,
                    QuoteRecord.status == "processing",
                )
                .values(
                    status="queued" if retry else "failed",
                    attempt=QuoteRecord.attempt + int(retry),
                    error=message,
                    updated_at=func.now(),
                )
                .returning(QuoteRecord)
            )
            if record and retry:
                db.add(QuoteOutbox(quote_id=record.id, attempt=record.attempt))
