"""Состояние запроса обратной связи по отправленному КП."""

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Index, LargeBinary, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class MailFeedback(Base):
    """Хранит один запрос обратной связи и его состояние доставки."""

    __tablename__ = "mail_feedback"
    __table_args__ = (Index("mail_feedback_due", "mailbox", "state", "due_at"),)

    mailbox: Mapped[str] = mapped_column(Text, primary_key=True)
    request_id: Mapped[str] = mapped_column(Text, primary_key=True)
    offer_id: Mapped[str] = mapped_column(Text)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(Text)
    followup_id: Mapped[str | None] = mapped_column(Text)
    message: Mapped[bytes | None] = mapped_column(LargeBinary)
    response_id: Mapped[str | None] = mapped_column(Text)
    first_id: Mapped[str | None] = mapped_column(Text)
    first_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    second_id: Mapped[str | None] = mapped_column(Text)
    second_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pause: Mapped[bool] = mapped_column(server_default="false")
    stop_reason: Mapped[str | None] = mapped_column(Text)
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    answer_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    replacement_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    followup_error: Mapped[str | None] = mapped_column(Text)
    error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    call_message_id: Mapped[int | None] = mapped_column(BigInteger)
    call_chat: Mapped[str | None] = mapped_column(Text)
    call_dirty: Mapped[bool] = mapped_column(server_default="false")
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    assignee_telegram_id: Mapped[int | None] = mapped_column(BigInteger)
    assignee_name: Mapped[str | None] = mapped_column(Text)
    assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
