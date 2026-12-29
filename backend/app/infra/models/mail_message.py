from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    LargeBinary,
    Numeric,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base
from app.mail.search_parameters import VehicleParameters
from app.services.offer_progress import OfferComparison, ProviderResults


class MailMessage(Base):
    """Описывает письмо, его обработку, ответ и связанное объявление."""

    __tablename__ = "mail_messages"
    __table_args__ = (
        CheckConstraint("category IS NULL OR category IN ('request', 'other', 'uncertain')"),
        CheckConstraint("received_at_source IS NULL OR received_at_source IN ('imap', 'observed')"),
        Index("mail_messages_history", "mailbox", text("received_at DESC"), text("uid DESC")),
        Index(
            "mail_messages_pending_processing",
            "mailbox",
            "validity",
            "uid",
            postgresql_where=text("status = 'pending_processing'"),
        ),
    )
    mailbox: Mapped[str] = mapped_column(Text, primary_key=True)
    message_id: Mapped[str] = mapped_column(Text, primary_key=True)
    uid: Mapped[int] = mapped_column(BigInteger)
    validity: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(Text)
    processing_error: Mapped[str | None] = mapped_column(Text)
    review_urls: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    review_text: Mapped[str | None] = mapped_column(Text)
    review_groups: Mapped[str | None] = mapped_column(Text)
    manual_batch: Mapped[str | None] = mapped_column(Text)
    manual_pdfs: Mapped[list[bytes] | None] = mapped_column(ARRAY(LargeBinary))
    selected_listing_url: Mapped[str | None] = mapped_column(Text)
    processing_stage: Mapped[str | None] = mapped_column(Text)
    search_providers: Mapped[dict[str, str] | None] = mapped_column(JSONB(none_as_null=True))
    search_results: Mapped[ProviderResults | None] = mapped_column(JSONB(none_as_null=True))
    extracted_parameters: Mapped[list[VehicleParameters | None] | None] = mapped_column(
        JSONB(none_as_null=True), deferred=True,
    )
    comparison: Mapped[OfferComparison | None] = mapped_column(JSONB(none_as_null=True), deferred=True)
    processing_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    processing_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    search_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    search_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    processing_claim: Mapped[UUID | None] = mapped_column(Uuid)
    incoming_references: Mapped[str | None] = mapped_column(Text)
    incoming_participants: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    incoming_automated: Mapped[bool | None] = mapped_column(Boolean)
    incoming_parse_error: Mapped[bool | None] = mapped_column(Boolean)
    category: Mapped[str | None] = mapped_column(Text)
    sender: Mapped[str | None] = mapped_column(Text)
    subject: Mapped[str | None] = mapped_column(Text)
    request_text: Mapped[str | None] = mapped_column(Text)
    response_text: Mapped[str | None] = mapped_column(Text)
    response_has_pdf: Mapped[bool | None] = mapped_column(Boolean)
    response_pdf: Mapped[bytes | None] = mapped_column(LargeBinary)
    listing_url: Mapped[str | None] = mapped_column(Text)
    seller_type: Mapped[str | None] = mapped_column(Text)
    listing_price_rub: Mapped[Decimal | None] = mapped_column(Numeric)
    markup_rub: Mapped[Decimal | None] = mapped_column(Numeric)
    vat_status: Mapped[str | None] = mapped_column(Text)
    applied_vat_rate: Mapped[Decimal | None] = mapped_column(Numeric)
    added_vat_rub: Mapped[Decimal | None] = mapped_column(Numeric)
    listing_city: Mapped[str | None] = mapped_column(Text)
    offer_vehicle: Mapped[str | None] = mapped_column(Text)
    search_summary: Mapped[str | None] = mapped_column(Text)
    offer_price_rub: Mapped[Decimal | None] = mapped_column(Numeric)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at_source: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
