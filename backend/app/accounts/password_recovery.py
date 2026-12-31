"""Подготовка писем и смена пароля по одноразовой ссылке."""

import secrets
from dataclasses import dataclass, field
from datetime import timedelta
from hashlib import sha256
from typing import Protocol

from app.accounts.errors import InvalidVerificationLink, VerificationSendLimit

RESET_TTL_MINUTES = 30
RESET_TTL = timedelta(minutes=RESET_TTL_MINUTES)


@dataclass(frozen=True)
class PasswordResetDelivery:
    """Хранит данные для отправки письма без записи токена в БД.

    :ivar email: Адрес электронной почты.
    :ivar token: Токен подтверждения операции.
    """

    email: str
    token: str = field(repr=False)


class PasswordResetStore(Protocol):
    """Хранит одноразовые ссылки и атомарно заменяет пароль."""

    async def issue_link(
        self,
        email: str,
        token_hash: str,
        daily_limit: int,
    ) -> bool:
        """Резервирует письмо для подтверждённого активного аккаунта.

        :param email: Адрес электронной почты.
        :param token_hash: Хеш токена подтверждения.
        :param daily_limit: Суточное ограничение числа операций.
        :returns: True, если ссылка выдана.
        """
        ...

    async def reset_password(self, token_hash: str, password: str) -> bool:
        """Погашает действительную ссылку, меняет пароль и отзывает все сессии.

        :param token_hash: Хеш токена подтверждения.
        :param password: Пароль для проверки учётных данных.
        :returns: True, если пароль успешно изменён.
        """
        ...


class PasswordResetMail(Protocol):
    """Отправляет владельцу адреса ссылку для смены пароля."""

    def ensure_available(self) -> None:
        """Проверяет настройки отправки без подключения к почте."""
        ...

    async def send_password_reset(self, email: str, token: str) -> None:
        """Отправляет письмо или сообщает об ошибке SMTP.

        :param email: Адрес электронной почты.
        :param token: Токен подтверждения операции.
        """
        ...


class PasswordRecovery:
    """Выдаёт ссылки для смены пароля без раскрытия наличия аккаунта.

    :ivar accounts: Хранилище учётных записей.
    :ivar mail: Почтовый сервис.
    :ivar daily_limit: Суточное ограничение числа операций.
    """

    def __init__(
        self,
        accounts: PasswordResetStore,
        mail: PasswordResetMail,
        daily_limit: int,
    ) -> None:
        """Принимает хранилище, отправителя и общую квоту писем за 24 часа.

        :param accounts: Хранилище учётных записей.
        :param mail: Почтовый сервис.
        :param daily_limit: Суточное ограничение числа операций.
        """
        self.accounts = accounts
        self.mail = mail
        self.daily_limit = daily_limit

    async def prepare(self, email: str) -> PasswordResetDelivery | None:
        """Готовит письмо, если аккаунт и квота позволяют выдать ссылку.

        :param email: Адрес электронной почты.
        :returns: Данные для отправки ссылки сброса, если есть, иначе None.
        """
        self.mail.ensure_available()
        token = secrets.token_urlsafe(32)
        try:
            issued = await self.accounts.issue_link(
                email,
                sha256(token.encode()).hexdigest(),
                self.daily_limit,
            )
        except VerificationSendLimit:
            return None
        return PasswordResetDelivery(email, token) if issued else None

    async def complete(self, token: str, password: str) -> None:
        """Заменяет пароль по действительной ссылке и завершает прежние сессии.

        :param token: Токен подтверждения операции.
        :param password: Пароль для проверки учётных данных.
        :raises InvalidVerificationLink: Ссылка недействительна или просрочена.
        """
        if not await self.accounts.reset_password(sha256(token.encode()).hexdigest(), password):
            raise InvalidVerificationLink
