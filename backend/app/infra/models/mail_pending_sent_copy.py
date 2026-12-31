from datetime import datetime

from sqlalchemy import (
    DateTime,
    LargeBinary,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class MailPendingSentCopy(Base):
    """Хранит копию отправленного письма до архивации в папке Sent.

    :cvar __tablename__: Имя таблицы в базе данных.
    :ivar mailbox: Почтовый ящик для операции.
    :ivar message_id: Идентификатор сообщения.
    :ivar message: Сообщение для обработки.
    :ivar created_at: Момент создания записи.
    """

    __tablename__ = "mail_pending_sent_copies"
    mailbox: Mapped[str] = mapped_column(Text, primary_key=True)
    message_id: Mapped[str] = mapped_column(Text, primary_key=True)
    message: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
