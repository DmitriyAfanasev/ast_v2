from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    LargeBinary,
    Text,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class MailPendingOutgoing(Base):
    """Хранит исходящее письмо и состояние его доставки до подтверждения.

    :cvar __tablename__: Имя таблицы в базе данных.
    :cvar __table_args__: Ограничения или индексы таблицы.
    :ivar mailbox: Почтовый ящик для операции.
    :ivar message_id: Идентификатор сообщения.
    :ivar uid: Номер письма в текущем поколении ящика.
    :ivar validity: Поколение ящика IMAP (UIDVALIDITY).
    :ivar message: Сообщение для обработки.
    :ivar state: Текущее состояние операции.
    :ivar attempts: Число выполненных попыток.
    :ivar resend_attempted: Зарезервирован ли повтор отправки.
    :ivar manual_review: Требуется ли проверка оператором.
    :ivar next_attempt: Время следующей попытки.
    :ivar created_at: Момент создания записи.
    """

    __tablename__ = "mail_pending_outgoing"
    __table_args__ = (
        CheckConstraint("state IN ('queued', 'sending', 'unknown')"),
        Index(
            "mail_outgoing_due",
            "mailbox",
            "next_attempt",
            postgresql_where=text("state = 'queued'"),
        ),
    )
    mailbox: Mapped[str] = mapped_column(Text, primary_key=True)
    message_id: Mapped[str] = mapped_column(Text, primary_key=True)
    uid: Mapped[int] = mapped_column(BigInteger)
    validity: Mapped[int] = mapped_column(BigInteger)
    message: Mapped[bytes] = mapped_column(LargeBinary)
    state: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    resend_attempted: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    manual_review: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    next_attempt: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
