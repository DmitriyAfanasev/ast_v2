from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    Boolean,
    DateTime,
    Text,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class User(Base):
    """Хранит учётную запись пользователя и признак активности.

    :cvar __tablename__: Имя таблицы в базе данных.
    :ivar id: Идентификатор записи.
    :ivar email: Адрес электронной почты.
    :ivar password_hash: Хеш пароля.
    :ivar active: Признак активности.
    :ivar email_confirmed: Подтверждён ли адрес электронной почты.
    :ivar verification_hash: Хеш кода подтверждения.
    :ivar verification_issued_at: Время выдачи подтверждения.
    :ivar reset_token_hash: Хеш токена сброса пароля.
    :ivar reset_issued_at: Время выдачи токена сброса.
    :ivar created_at: Момент создания записи.
    :ivar first_name: Имя пользователя.
    :ivar last_name: Фамилия пользователя.
    :ivar middle_name: Отчество пользователя.
    :ivar phone: Контактный номер телефона.
    :ivar telegram: Контакт в Telegram.
    :ivar max_contact: Контакт в MAX.
    """

    __tablename__ = "auth_users"
    id: Mapped[UUID] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(Text, unique=True)
    password_hash: Mapped[str] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    email_confirmed: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    verification_hash: Mapped[str | None] = mapped_column(Text, unique=True)
    verification_issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reset_token_hash: Mapped[str | None] = mapped_column(Text, unique=True)
    reset_issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    first_name: Mapped[str | None] = mapped_column(Text)
    last_name: Mapped[str | None] = mapped_column(Text)
    middle_name: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(Text)
    telegram: Mapped[str | None] = mapped_column(Text)
    max_contact: Mapped[str | None] = mapped_column(Text)
