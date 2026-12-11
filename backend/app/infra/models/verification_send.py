"""Учёт попыток отправки писем подтверждения для общей квоты."""

from datetime import datetime

from sqlalchemy import DateTime
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class VerificationSend(Base):
    """Хранит время резервирования отправки без адреса и токена."""

    __tablename__ = "auth_verification_sends"
    id: Mapped[int] = mapped_column(primary_key=True)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
