from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class QuoteOutbox(Base):
    """Фиксирует задание заявки до публикации в очередь.

    :cvar __tablename__: Имя таблицы в базе данных.
    :cvar __table_args__: Ограничения или индексы таблицы.
    :ivar id: Идентификатор записи.
    :ivar quote_id: Идентификатор заявки на КП.
    :ivar attempt: Номер попытки обработки.
    :ivar created_at: Момент создания записи.
    :ivar published_at: Момент публикации.
    """

    __tablename__ = "quote_outbox"
    __table_args__ = (
        UniqueConstraint("quote_id", "attempt"),
        Index("quote_outbox_unsent", "id", postgresql_where=text("published_at IS NULL")),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    quote_id: Mapped[UUID] = mapped_column(ForeignKey("quotes.id"))
    attempt: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
