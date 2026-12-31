"""Общая квота писем регистрации и восстановления учётных записей."""

from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts.errors import VerificationSendLimit
from app.infra.models import VerificationSend

_SEND_LOCK = 0x41535445564C


async def lock_mail_quota(session: AsyncSession) -> None:
    """Сериализует резервирование отправок до завершения транзакции.

    :param session: Сессия базы данных для текущей операции.
    """
    await session.execute(select(func.pg_advisory_xact_lock(_SEND_LOCK)))


async def reserve_mail_send(session: AsyncSession, now: datetime, daily_limit: int) -> None:
    """Учитывает попытку SMTP в скользящем окне в 24 часа под блокировкой.

    :param session: Сессия базы данных для текущей операции.
    :param now: Момент, относительно которого выполняется проверка.
    :param daily_limit: Суточное ограничение числа операций.
    :raises VerificationSendLimit: Исчерпан лимит отправок.
    """
    await session.execute(
        delete(VerificationSend).where(VerificationSend.issued_at <= now - timedelta(days=1)),
    )
    count = await session.scalar(select(func.count()).select_from(VerificationSend))
    if count is not None and count >= daily_limit:
        raise VerificationSendLimit
    session.add(VerificationSend(issued_at=now))
