"""Внутренние типы данных учётных записей."""

from dataclasses import dataclass, field
from typing import TypedDict
from uuid import UUID


class AccountIdentity(TypedDict):
    """Идентифицирует учётную запись без данных сессии.

    :ivar id: Уникальный идентификатор записи.
    :ivar email: Адрес электронной почты.
    """

    id: UUID
    email: str


class SessionUser(AccountIdentity):
    """Описывает пользователя сессии и действующие роли и разрешения.

    :ivar roles: Назначенные роли.
    :ivar permissions: Разрешения пользователя.
    """

    roles: list[str]
    permissions: list[str]


@dataclass(frozen=True)
class SignedInAccount:
    """Возвращает владельца и токен вновь открытой сессии.

    :ivar user: Пользователь, выполняющий операцию.
    :ivar token: Токен подтверждения операции.
    """

    user: AccountIdentity
    token: str = field(repr=False)


@dataclass(frozen=True)
class AccountProfile:
    """Хранит необязательные имя и контакты владельца аккаунта.

    :ivar first_name: Имя пользователя.
    :ivar last_name: Фамилия пользователя.
    :ivar middle_name: Отчество пользователя.
    :ivar phone: Контактный номер телефона.
    :ivar telegram: Контакт в Telegram.
    :ivar max_contact: Контакт в MAX.
    """

    first_name: str | None = None
    last_name: str | None = None
    middle_name: str | None = None
    phone: str | None = None
    telegram: str | None = None
    max_contact: str | None = None
