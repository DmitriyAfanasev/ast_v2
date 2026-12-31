from uuid import UUID

from sqlalchemy import ForeignKey, Index
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class QuoteOwner(Base):
    """Связывает заявку на КП с создавшим её пользователем.

    :cvar __tablename__: Имя таблицы в базе данных.
    :cvar __table_args__: Ограничения или индексы таблицы.
    :ivar quote_id: Идентификатор заявки на КП.
    :ivar user_id: Идентификатор пользователя.
    """

    __tablename__ = "quote_owners"
    __table_args__ = (Index("quote_owners_user", "user_id"),)
    quote_id: Mapped[UUID] = mapped_column(
        ForeignKey("quotes.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[UUID] = mapped_column(ForeignKey("auth_users.id"))
