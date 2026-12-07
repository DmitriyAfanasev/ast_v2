"""Внутренние типы данных учётных записей."""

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
