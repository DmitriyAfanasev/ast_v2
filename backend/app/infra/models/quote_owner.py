from uuid import UUID

from sqlalchemy import ForeignKey, Index
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class QuoteOwner(Base):
    """Связывает заявку на КП с создавшим её пользователем."""

    __tablename__ = "quote_owners"
    __table_args__ = (Index("quote_owners_user", "user_id"),)
    quote_id: Mapped[UUID] = mapped_column(
        ForeignKey("quotes.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[UUID] = mapped_column(ForeignKey("auth_users.id"))
