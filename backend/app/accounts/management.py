"""Просмотр пользователей и управление доступом к аккаунтам."""

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from app.accounts.models import AccountProfile
from app.domain.errors import StateConflict

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ManagedAccount:
    """Описывает аккаунт без секретов и число созданных заявок на КП."""

    id: UUID
    email: str
    active: bool
    email_confirmed: bool
    created_at: datetime
    profile: AccountProfile
    roles: list[str]
    quotes_total: int
    quotes_month: int


@dataclass(frozen=True)
class AccountPage:
    """Возвращает страницу аккаунтов и число совпадений поиска."""

    items: list[ManagedAccount]
    total: int


class ManagedAccounts(Protocol):
    """Задаёт хранилище для административного просмотра и блокировки."""

    async def list_accounts(
        self,
        query: str,
        offset: int,
        limit: int,
        *,
        active: bool | None = None,
        email_confirmed: bool | None = None,
    ) -> AccountPage:
        """Возвращает аккаунты, включая заблокированные и неподтверждённые."""
        ...

    async def set_active(self, user_id: UUID, active: bool) -> None:
        """Идемпотентно меняет доступ; при блокировке отзывает все сессии."""
        ...


async def change_account_access(
    accounts: ManagedAccounts,
    actor_id: UUID,
    user_id: UUID,
    active: bool,
) -> None:
    """Меняет доступ, запрещая администратору блокировать собственный аккаунт."""
    if actor_id == user_id and not active:
        raise StateConflict("Нельзя заблокировать собственный аккаунт")
    await accounts.set_active(user_id, active)
    logger.info(
        "Account access updated",
        extra={
            "event_fields": {
                "actor_id": str(actor_id),
                "user_id": str(user_id),
                "active": active,
            }
        },
    )
