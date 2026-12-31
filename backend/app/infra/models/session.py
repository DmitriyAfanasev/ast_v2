from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class Session(Base):
    """Хранит хеш сессии, пользователя и срок действия.

    :cvar __tablename__: Имя таблицы в базе данных.
    :cvar __table_args__: Ограничения или индексы таблицы.
    :ivar session_hash: Хеш идентификатора сессии.
    :ivar user_id: Идентификатор пользователя.
    :ivar created_at: Момент создания записи.
    :ivar expires_at: Конец срока действия.
    """

    __tablename__ = "auth_sessions"
    __table_args__ = (Index("auth_sessions_expiry", "expires_at"),)
    session_hash: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("auth_users.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
