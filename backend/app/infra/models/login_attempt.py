from datetime import datetime

from sqlalchemy import (
    DateTime,
    Integer,
    Text,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class LoginAttempt(Base):
    """Хранит счётчик неудачных входов и срок блокировки для email.

    :cvar __tablename__: Имя таблицы в базе данных.
    :ivar email: Адрес электронной почты.
    :ivar failures: Число неудачных попыток.
    :ivar locked_until: Срок действия блокировки.
    :ivar updated_at: Момент последнего изменения.
    """

    __tablename__ = "auth_login_attempts"
    email: Mapped[str] = mapped_column(Text, primary_key=True)
    failures: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
