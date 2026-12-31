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
        """Резервирует отправку и записывает хеш токена в одной транзакции.

        :param email: Адрес электронной почты.
        :param token_hash: Хеш токена подтверждения.
        :param create: Создавать ли отсутствующую запись.
        :param daily_limit: Суточное ограничение числа операций.
        :returns: Данные учётной записи, если есть, иначе None.
        """
        ...

    async def confirm_email(
        self,
        token_hash: str,
        password: str,
        old_session: str | None,
    ) -> str | None:
        """Однократно подтверждает аккаунт и возвращает токен новой сессии.

        :param token_hash: Хеш токена подтверждения.
        :param password: Пароль для проверки учётных данных.
        :param old_session: Прежняя сессия пользователя.
        :returns: Токен сессии, если есть, иначе None.
        """
        ...


class VerificationMail(Protocol):
    """Отправляет ссылку для подтверждения регистрации."""

    def ensure_available(self) -> None:
        """Проверяет наличие настроек отправки без подключения к почте."""
        ...

    async def send_verification(self, email: str, token: str) -> None:
        """Отправляет письмо или сообщает о сбое отправки.

        :param email: Адрес электронной почты.
        :param token: Токен подтверждения операции.
        """
        ...


class Registration:
    """Связывает создание аккаунта, отправку письма и подтверждение.

    :ivar accounts: Хранилище учётных записей.
    :ivar mail: Почтовый сервис.
    :ivar daily_limit: Суточное ограничение числа операций.
    """

    def __init__(
        self,
        accounts: PendingAccounts,
        mail: VerificationMail,
        daily_limit: int,
    ) -> None:
        """Принимает хранилище, отправителя и квоту за 24 часа.

        :param accounts: Хранилище учётных записей.
        :param mail: Почтовый сервис.
        :param daily_limit: Суточное ограничение числа операций.
        """
        self.accounts = accounts
        self.mail = mail
        self.daily_limit = daily_limit

    async def send_link(self, email: str, *, create: bool) -> AccountIdentity | None:
        """Записывает ссылку перед отправкой, чтобы сбой SMTP допускал повтор.

        :param email: Адрес электронной почты.
        :param create: Создавать ли отсутствующую запись.
        :returns: Данные учётной записи, если есть, иначе None.
        """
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
        """Создаёт сессию только вместе с подтверждением действующей ссылки.

        :param token: Токен подтверждения операции.
        :param password: Пароль для проверки учётных данных.
        :param old_session: Прежняя сессия пользователя.
        :returns: Токен новой сессии.
        :raises InvalidVerificationLink: Ссылка недействительна или просрочена.
        """
        session = await self.accounts.confirm_email(
            sha256(token.encode()).hexdigest(),
            password,
            old_session,
        )
        if session is None:
            raise InvalidVerificationLink
        return session
