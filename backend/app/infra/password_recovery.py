"""Хранение ссылок и восстановление пароля в PostgreSQL."""

import asyncio
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts.password_recovery import RESET_TTL
from app.accounts.registration import RESEND_INTERVAL
from app.core.security import hash_password
from app.infra.account_mail_quota import lock_mail_quota, reserve_mail_send
from app.infra.models import LoginAttempt, Session, User


class PostgresPasswordReset:
    """Хранит хеш ссылки и отзывает сессии при смене пароля.

    :ivar session: Сессия базы данных для текущей операции.
    """

    def __init__(self, session: AsyncSession) -> None:
        """Принимает сессию БД текущего запроса.

        :param session: Сессия базы данных для текущей операции.
        """
        self.session = session

    async def issue_link(
        self,
        email: str,
        token_hash: str,
        daily_limit: int,
    ) -> bool:
        """Заменяет предыдущую ссылку с учётом паузы и квоты отправки.

        :param email: Адрес электронной почты.
        :param token_hash: Хеш токена подтверждения.
        :param daily_limit: Суточное ограничение числа операций.
        :returns: True, если ссылка выдана.
        """
        async with self.session.begin():
            await lock_mail_quota(self.session)
            user = await self.session.scalar(
                select(User)
                .where(User.email == email, User.active.is_(True), User.email_confirmed.is_(True))
                .with_for_update(),
            )
            if user is None:
                return False
            now: datetime = (
                await self.session.execute(select(func.clock_timestamp()))
            ).scalar_one()
            if user.reset_issued_at and user.reset_issued_at > now - RESEND_INTERVAL:
                return False
            await reserve_mail_send(self.session, now, daily_limit)
            user.reset_token_hash = token_hash
            user.reset_issued_at = now
            return True

    async def reset_password(self, token_hash: str, password: str) -> bool:
        """В одной транзакции погашает ссылку, меняет пароль и завершает сессии.

        :param token_hash: Хеш токена подтверждения.
        :param password: Пароль для проверки учётных данных.
        :returns: True, если пароль успешно изменён.
        """
        async with self.session.begin():
            user = await self.session.scalar(
                select(User)
                .where(
                    User.reset_token_hash == token_hash,
                    User.reset_issued_at > func.clock_timestamp() - RESET_TTL,
                    User.active.is_(True),
                    User.email_confirmed.is_(True),
                )
                .with_for_update(),
            )
            if user is None:
                return False
            user.password_hash = await asyncio.to_thread(hash_password, password)
            user.reset_token_hash = None
            await self.session.execute(delete(Session).where(Session.user_id == user.id))
            await self.session.execute(delete(LoginAttempt).where(LoginAttempt.email == user.email))
            return True
