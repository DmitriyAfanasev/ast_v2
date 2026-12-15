"""Проверки административного просмотра пользователей и управления доступом."""

from collections.abc import Callable
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from app.accounts.management import (
    AccountPage,
    ManagedAccount,
    ManagedAccounts,
    change_account_access,
)
from app.accounts.models import AccountProfile, SessionUser
from app.accounts.ports import SessionAccounts
from app.api.main import app
from app.core.security import COOKIE_NAME
from app.domain.errors import EntityNotFound, StateConflict
from fastapi import status

ACTOR_ID = uuid4()


class Accounts:
    """Задаёт постоянного пользователя для проверки защиты собственного аккаунта."""

    async def get_user(self, token: str) -> SessionUser:
        """Возвращает роли согласно тестовой cookie."""
        return {"id": ACTOR_ID, "email": "admin@test.org", "roles": [token], "permissions": []}


async def test_cannot_block_self() -> None:
    """Запрещает блокировку своего аккаунта до обращения к хранилищу."""
    accounts = AsyncMock(spec=ManagedAccounts)
    with pytest.raises(StateConflict):
        await change_account_access(accounts, ACTOR_ID, ACTOR_ID, False)
    accounts.set_active.assert_not_awaited()
    await change_account_access(accounts, ACTOR_ID, ACTOR_ID, True)
    accounts.set_active.assert_awaited_once_with(ACTOR_ID, True)


async def test_admin_users_api(dishka_overrides: Callable[[dict[type, object]], None]) -> None:
    """Проверяет права, профиль, поиск, блокировку, ошибки и защиту источника."""
    accounts = AsyncMock(spec=ManagedAccounts)
    user_id = uuid4()
    profile = AccountProfile("Иван", "Иванов", "Иванович", "+79991234567", "ivan", "ivanmax")
    accounts.list_accounts.return_value = AccountPage(
        [
            ManagedAccount(
                user_id,
                "ivan@example.org",
                True,
                True,
                datetime.now(UTC),
                profile,
                ["user"],
                10,
                3,
            ),
        ],
        1,
    )
    dishka_overrides({ManagedAccounts: accounts, SessionAccounts: Accounts()})
    url = "/api/admin/users"
    access_url = f"{url}/{user_id}/access"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        for method, path, body in [("GET", url, None), ("PATCH", access_url, {"active": False})]:
            assert (
                await client.request(method, path, json=body)
            ).status_code == status.HTTP_401_UNAUTHORIZED
            client.cookies.set(COOKIE_NAME, "user")
            assert (
                await client.request(method, path, json=body)
            ).status_code == status.HTTP_403_FORBIDDEN
            client.cookies.clear()
        accounts.list_accounts.assert_not_awaited()
        accounts.set_active.assert_not_awaited()
        client.cookies.set(COOKIE_NAME, "admin")
        response = await client.get(url, params={"query": " Иван ", "offset": 20, "limit": 10})
        assert response.status_code == status.HTTP_200_OK
        assert response.headers["cache-control"] == "no-store"
        accounts.list_accounts.assert_awaited_once_with(
            "Иван",
            20,
            10,
            active=None,
            email_confirmed=None,
        )
        await client.get(url, params={"active": "false", "email_confirmed": "true"})
        accounts.list_accounts.assert_awaited_with(
            "",
            0,
            20,
            active=False,
            email_confirmed=True,
        )
        entry = response.json()["items"][0]
        assert entry["profile"] == vars(profile)
        assert entry["quotes_total"] == 10 and entry["quotes_month"] == 3
        assert set(entry) == {
            "id",
            "email",
            "active",
            "email_confirmed",
            "created_at",
            "profile",
            "roles",
            "quotes_total",
            "quotes_month",
        }
        assert (
            await client.get(url, params={"offset": -1})
        ).status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert (
            await client.get(url, params={"limit": 101})
        ).status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        blocked = await client.patch(
            access_url, json={"active": False}, headers={"origin": "https://other.example"}
        )
        assert blocked.status_code == status.HTTP_403_FORBIDDEN
        self_blocked = await client.patch(f"{url}/{ACTOR_ID}/access", json={"active": False})
        assert self_blocked.status_code == status.HTTP_409_CONFLICT
        accounts.set_active.assert_not_awaited()
        for active in (False, True):
            response = await client.patch(access_url, json={"active": active})
            assert response.json() == {"active": active}
            accounts.set_active.assert_awaited_with(user_id, active)
        accounts.set_active.side_effect = EntityNotFound("Пользователь не найден")
        assert (
            await client.patch(access_url, json={"active": False})
        ).status_code == status.HTTP_404_NOT_FOUND
