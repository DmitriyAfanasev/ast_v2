"""События доступа к кабинету без секретов сессии."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Identity,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.accounts.channels import Action, Method
from app.infra.models.base import Base


class AuthEvent(Base):
    """Записывается в транзакции успешной операции с аккаунтом."""

    __tablename__ = "auth_events"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("auth_users.id", ondelete="CASCADE"))
    action: Mapped[Action] = mapped_column(Text)
    method: Mapped[Method] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.clock_timestamp(),
    )


class Channel(Base):
    """Связывает внешний идентификатор только с одним владельцем."""

    __tablename__ = "auth_channels"
    __table_args__ = (UniqueConstraint("user_id", "provider"),)
    provider: Mapped[str] = mapped_column(primary_key=True)
    subject: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("auth_users.id", ondelete="CASCADE"))


class Code(Base):
    """Хранит только хеш разрешения и контекст его применения."""

    __tablename__ = "auth_channel_codes"
    digest: Mapped[str] = mapped_column(primary_key=True)
    purpose: Mapped[str]
    provider: Mapped[str]
    subject: Mapped[int] = mapped_column(BigInteger)
    user_id: Mapped[UUID | None] = mapped_column(ForeignKey("auth_users.id", ondelete="CASCADE"))
    address: Mapped[str | None]
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    used: Mapped[bool] = mapped_column(server_default=text("false"))
