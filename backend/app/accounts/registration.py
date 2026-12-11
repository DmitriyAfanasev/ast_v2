"""Самостоятельная регистрация с подтверждением адреса через письмо."""

import secrets
from datetime import timedelta
from hashlib import sha256
from typing import Protocol

from app.accounts.errors import InvalidVerificationLink
from app.accounts.models import AccountIdentity

LINK_TTL_HOURS = 24
LINK_TTL = timedelta(hours=LINK_TTL_HOURS)
RESEND_INTERVAL = timedelta(minutes=2)


class PendingAccounts(Protocol):
    """Хранит ожидающие подтверждения аккаунты и лимит выдачи ссылок."""

    async def issue_link(
        self,
        email: str,
        token_hash: str,
        *,
        create: bool,
        daily_limit: int,
    ) -> AccountIdentity | None:
        """Резервирует отправку и записывает хеш токена в одной транзакции."""
        ...

    async def confirm_email(
        self,
        token_hash: str,
        password: str,
        old_session: str | None,
    ) -> str | None:
        """Однократно подтверждает аккаунт и возвращает токен новой сессии."""
        ...


class VerificationMail(Protocol):
    """Отправляет ссылку для подтверждения регистрации."""

    def ensure_available(self) -> None:
        """Проверяет наличие настроек отправки без подключения к почте."""
        ...

    async def send_verification(
        self,
        email: str,
        token: str,
    ) -> None:
        """Отправляет письмо или сообщает о сбое отправки."""
        ...


class Registration:
    """Связывает создание аккаунта, отправку письма и подтверждение."""

    def __init__(
        self,
        accounts: PendingAccounts,
        mail: VerificationMail,
        daily_limit: int,
    ) -> None:
        """Принимает хранилище, отправителя и квоту за 24 часа."""
        self.accounts = accounts
        self.mail = mail
        self.daily_limit = daily_limit

    async def send_link(
        self,
        email: str,
        *,
        create: bool,
    ) -> AccountIdentity | None:
        """Записывает ссылку перед отправкой, чтобы сбой SMTP допускал повтор."""
        self.mail.ensure_available()
        token = secrets.token_urlsafe(32)
        user = await self.accounts.issue_link(
            email,
            sha256(token.encode()).hexdigest(),
            create=create,
            daily_limit=self.daily_limit,
        )
        if user is not None:
            await self.mail.send_verification(user["email"], token)
        return user

    async def confirm(
        self,
        token: str,
        password: str,
        old_session: str | None,
    ) -> str:
        """Создаёт сессию только вместе с подтверждением действующей ссылки."""
        session = await self.accounts.confirm_email(
            sha256(token.encode()).hexdigest(), password, old_session,
        )
        if session is None:
            raise InvalidVerificationLink
        return session
