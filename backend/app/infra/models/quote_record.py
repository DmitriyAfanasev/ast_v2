from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    Integer,
    Numeric,
    Text,
    false,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class QuoteRecord(Base):
    """Хранит заявку на КП, её состояние, попытки и этапы обработки."""

    __tablename__ = "quotes"
    __table_args__ = (
        CheckConstraint("status IN ('queued', 'processing', 'ready', 'failed')"),
        CheckConstraint("attempt > 0"),
        CheckConstraint("branding IN ('ast', 'anonymous')", name="ck_quotes_branding"),
        CheckConstraint(
            "manual_price_rub > 0 AND manual_price_rub <= 9999999999.99",
            name="ck_quotes_manual_price_rub",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(Text)
    platform: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    attempt: Mapped[int] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    result_key: Mapped[str | None] = mapped_column(Text)
    manual_price_rub: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    equipment: Mapped[list[str] | None] = mapped_column(JSON)
    branding: Mapped[str] = mapped_column(Text, server_default="ast")
    include_company_details: Mapped[bool] = mapped_column(server_default=false())
    manager_name: Mapped[str | None] = mapped_column(Text)
    manager_phone: Mapped[str | None] = mapped_column(Text)
    manager_email: Mapped[str | None] = mapped_column(Text)
    processing_stage: Mapped[str | None] = mapped_column(Text)
    processing_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    search_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    processing_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
