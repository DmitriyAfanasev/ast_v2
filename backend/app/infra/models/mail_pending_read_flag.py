from sqlalchemy import BigInteger, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class MailPendingReadFlag(Base):
    """Ставит в очередь выставление флага прочтения для письма."""

    __tablename__ = "mail_pending_read_flags"
    mailbox: Mapped[str] = mapped_column(Text, primary_key=True)
    validity: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    uid: Mapped[int] = mapped_column(BigInteger, primary_key=True)
