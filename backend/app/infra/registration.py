"""Хранит регистрацию и ограничивает отправку писем в PostgreSQL."""

import asyncio
from datetime import datetime
from uuid import uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts.errors import AccountAlreadyExists
from app.accounts.models import AccountIdentity
from app.accounts.registration import LINK_TTL, RESEND_INTERVAL
from app.core.security import DUMMY_HASH, hash_password
from app.infra.account_mail_quota import lock_mail_quota, reserve_mail_send
from app.infra.models import LoginAttempt, User, UserRole
from app.infra.models.access import AuthEvent
from app.infra.session_tokens import issue_session


class PostgresRegistration:
    """Записывает только хеш ссылки и расход квоты подтверждения.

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
        *,
        create: bool,
        daily_limit: int,
    ) -> AccountIdentity | None:
        """Резервирует попытку, меняет ссылку и при регистрации создаёт аккаунт.

        :param email: Адрес электронной почты.
        :param token_hash: Хеш токена подтверждения.
        :param create: Создавать ли отсутствующую запись.
        :param daily_limit: Суточное ограничение числа операций.
        :returns: Данные учётной записи, если есть, иначе None.
        :raises AccountAlreadyExists: Учётная запись уже существует.
        """
        async with self.session.begin():
            await lock_mail_quota(self.session)
            user = await self.session.scalar(
                select(User).where(User.email == email).with_for_update()
            )
            now: datetime = (
                await self.session.execute(select(func.clock_timestamp()))
            ).scalar_one()
            if create:
                if user is not None:
                    raise AccountAlreadyExists
                user = await self.session.scalar(
                    insert(User)
                    .values(
                        id=uuid4(), email=email, password_hash=DUMMY_HASH, email_confirmed=False
                    )
                    .on_conflict_do_nothing(index_elements=[User.email])
                    .returning(User),
                )
                if user is None:
                    raise AccountAlreadyExists
                self.session.add(UserRole(user_id=user.id, role_name="user"))
            elif user is None or not user.active or user.email_confirmed:
                return None
            elif (
                user.verification_issued_at and user.verification_issued_at > now - RESEND_INTERVAL
            ):
                return None
            await reserve_mail_send(self.session, now, daily_limit)
            user.verification_hash = token_hash
            user.verification_issued_at = now
            return {"id": user.id, "email": user.email}

    async def confirm_email(
        self,
        token_hash: str,
        password: str,
        old_session: str | None,
    ) -> str | None:
        """Однократно подтверждает адрес, сохраняет пароль и выдаёт сессию в одной транзакции.

        :param token_hash: Хеш токена подтверждения.
        :param password: Пароль для проверки учётных данных.
        :param old_session: Прежняя сессия пользователя.
        :returns: Токен сессии, если есть, иначе None.
        """
        async with self.session.begin():
            user = await self.session.scalar(
                select(User)
                .where(
                    User.verification_hash == token_hash,
                    User.verification_issued_at > func.clock_timestamp() - LINK_TTL,
                    User.active.is_(True),
                    User.email_confirmed.is_(False),
                )
                .with_for_update(),
            )
            if user is None:
                return None
            user.password_hash = await asyncio.to_thread(hash_password, password)
            user.email_confirmed = True
            self.session.add(AuthEvent(user_id=user.id, action="register", method="email"))
            user.verification_hash = None
            user.verification_issued_at = None
            await self.session.execute(delete(LoginAttempt).where(LoginAttempt.email == user.email))
            return await issue_session(self.session, user.id, old_session)
