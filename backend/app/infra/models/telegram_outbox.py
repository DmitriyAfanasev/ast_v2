"""Постоянная очередь сообщений для закрытой группы."""

from datetime import date, datetime

from sqlalchemy import DateTime, Index, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class TelegramOutbox(Base):
    """Хранит оставшиеся части сообщения и отметки о сформированных сводках."""

    __tablename__ = "telegram_outbox"
    __table_args__ = (
        UniqueConstraint("mailbox", "chat_id", "report_day"),
        Index(
            "telegram_due",
            "mailbox",
            "chat_id",
            "next_attempt",
            postgresql_where=text("parts IS NOT NULL"),
        ),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    mailbox: Mapped[str] = mapped_column(Text)
    chat_id: Mapped[str] = mapped_column(Text)
    pdf_message_id: Mapped[str | None] = mapped_column(Text)
    reply_to_request_id: Mapped[str | None] = mapped_column(Text)
    report_day: Mapped[date | None]
    parts: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    next_attempt: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
