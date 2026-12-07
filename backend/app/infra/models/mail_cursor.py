from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class MailCursor(Base):
    """Хранит последний обработанный UID и UIDVALIDITY для почтового ящика."""

    __tablename__ = "mail_cursors"
    __table_args__ = (
        CheckConstraint(
            "(validity IS NULL AND uid IS NULL) OR (validity IS NOT NULL AND uid IS NOT NULL)"
        ),
    )
    mailbox: Mapped[str] = mapped_column(Text, primary_key=True)
    validity: Mapped[int | None] = mapped_column(BigInteger)
    uid: Mapped[int | None] = mapped_column(BigInteger)
    imported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
