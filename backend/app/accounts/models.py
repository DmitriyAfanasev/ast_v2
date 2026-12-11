"""Внутренние типы данных учётных записей."""

from dataclasses import dataclass, field
from typing import TypedDict
from uuid import UUID


class AccountIdentity(TypedDict):
    """Идентифицирует учётную запись без данных сессии."""

    id: UUID
    email: str


class SessionUser(AccountIdentity):
    """Описывает пользователя сессии и действующие роли и разрешения."""

    roles: list[str]
    permissions: list[str]


@dataclass(frozen=True)
class SignedInAccount:
    """Возвращает владельца и токен вновь открытой сессии."""

    user: AccountIdentity
    token: str = field(repr=False)


@dataclass(frozen=True)
class AccountProfile:
    """Хранит необязательные имя и контакты владельца аккаунта."""

    first_name: str | None = None
    last_name: str | None = None
    middle_name: str | None = None
    phone: str | None = None
    telegram: str | None = None
    max_contact: str | None = None
