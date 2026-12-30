"""Проверки прав доступа к списку исключённых продавцов."""

from collections.abc import Callable
from uuid import UUID, uuid4

import httpx
from app.accounts.models import SessionUser
from app.accounts.ports import SessionAccounts
from app.api.main import app
from app.core.security import COOKIE_NAME
from app.domain.errors import EntityNotFound
from app.domain.seller_exclusions import SellerExclusion, SellerExclusions
from fastapi import status

URL = "/api/mail/seller-exclusions"


class Accounts:
    """Возвращает сессии с ролями по тестовому токену."""

    async def get_user(self, token: str) -> SessionUser:
        """Моделирует администратора и обычного пользователя."""
        return {"id": uuid4(), "email": "test@example.org", "roles": [token], "permissions": []}


class Exclusions:
    """Хранит записи на время проверки HTTP-маршрутов."""

    def __init__(self) -> None:
        """Создаёт пустой список."""
        self.entries: dict[UUID, SellerExclusion] = {}

    async def list(self) -> list[SellerExclusion]:
        """Возвращает текущие записи."""
        return list(self.entries.values())

    async def save(self, entry: SellerExclusion, *, create: bool) -> None:
        """Записывает переданное название."""
        if not create and entry.id not in self.entries:
            raise EntityNotFound("Запись продавца не найдена")
        self.entries[entry.id] = entry

    async def delete(self, entry_id: UUID) -> None:
        """Удаляет запись по её идентификатору."""
        if self.entries.pop(entry_id, None) is None:
            raise EntityNotFound("Запись продавца не найдена")


async def test_admin_manages_sellers(
    dishka_overrides: Callable[[dict[type, object]], None],
) -> None:
    """Проверяет доступ к операциям, изменение записи и проверку источника запроса."""
    dishka_overrides({SellerExclusions: Exclusions(), SessionAccounts: Accounts()})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        assert (await client.get(URL)).status_code == status.HTTP_401_UNAUTHORIZED
        client.cookies.set(COOKIE_NAME, "user")
        assert (await client.get(URL)).status_code == status.HTTP_403_FORBIDDEN
        client.cookies.set(COOKIE_NAME, "admin")
        blocked = await client.post(
            URL,
            json={"name": "Тест Авто"},
            headers={"origin": "https://other.example"},
        )
        assert blocked.status_code == status.HTTP_403_FORBIDDEN

        created = await client.post(URL, json={"name": "Тест   Авто"})
        assert created.status_code == status.HTTP_201_CREATED
        entry = created.json()
        assert entry["name"] == "Тест Авто"
        assert entry["match_type"] == "exact"
        assert (await client.get(URL)).json() == [entry]
        item_url = f"{URL}/{entry['id']}"
        invalid = await client.put(item_url, json={"name": "Атлас", "match_type": "regex"})
        assert invalid.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        rule = {"name": "Атлас", "match_type": "word_prefix"}
        updated = await client.put(item_url, json=rule)
        assert updated.json() == {"id": entry["id"], **rule}
        assert (await client.get(URL)).json() == [updated.json()]
        assert (await client.delete(item_url)).status_code == status.HTTP_204_NO_CONTENT
        assert (await client.get(URL)).json() == []
        assert (await client.delete(item_url)).status_code == status.HTTP_404_NOT_FOUND
