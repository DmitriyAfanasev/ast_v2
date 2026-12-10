from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from app.accounts.errors import AccountAlreadyExists
from app.accounts.models import AccountIdentity, AccountProfile, SessionUser
from app.accounts.ports import AccountAdministration, AccountProfiles, SessionAccounts
from app.api.main import app
from app.core.security import hash_password, session_hash, verify_password
from app.quotes.models import Quote, Status
from app.quotes.quota import DAILY_QUOTE_LIMIT, QuoteQuotaExceeded
from app.quotes.user_ports import UserQuotes


class MemoryAuth:
    """Хранит тестовые сессии в памяти."""

    def __init__(self) -> None:
        """Создаёт тестового пользователя без активных сессий."""
        self.user: AccountIdentity = {"id": uuid4(), "email": "user@example.com"}
        self.sessions: dict[str, SessionUser] = {}
        self.counter = 0

    async def authenticate(
        self,
        email: str,
        password: str,
    ) -> AccountIdentity | None:
        """Проверяет учётные данные тестового пользователя."""
        return (
            self.user
            if email.lower().strip() == self.user["email"] and password == "correct-password"
            else None
        )

    async def create_session(
        self,
        user_id: UUID,
        old_session: str | None = None,
    ) -> str:
        """Создаёт тестовую сессию и удаляет предыдущую при наличии."""
        assert user_id == self.user["id"]
        if old_session:
            self.sessions.pop(old_session, None)
        self.counter += 1
        session = f"session-{self.counter}"
        self.sessions[session] = {**self.user, "roles": ["user"], "permissions": []}
        return session

    async def get_user(
        self,
        session: str,
    ) -> SessionUser | None:
        """Возвращает профиль тестовой сессии."""
        return self.sessions.get(session)

    async def delete_session(
        self,
        session: str,
    ) -> None:
        """Удаляет тестовую сессию, если она существует."""
        self.sessions.pop(session, None)


class OwnerRepo:
    def __init__(self, owner):
        self.owner = owner

    async def owned_by(self, quote_id, user_id):
        return user_id == self.owner

    async def get(self, quote_id):
        return None


class MemoryRegistration:
    """Создаёт учётные записи в памяти для проверки HTTP-контракта."""

    def __init__(self) -> None:
        """Инициализирует пустой список адресов."""
        self.users: dict[str, AccountIdentity] = {}

    async def create_user(
        self,
        email: str,
        password: str,
    ) -> AccountIdentity:
        """Создаёт пользователя или сообщает о занятом адресе."""
        if email in self.users:
            raise AccountAlreadyExists
        user: AccountIdentity = {"id": uuid4(), "email": email}
        self.users[email] = user
        return user


class MemoryProfiles:
    """Хранит профили по идентификатору аккаунта."""

    def __init__(self) -> None:
        """Создаёт хранилище для теста."""
        self.data: dict[UUID, AccountProfile] = {}

    async def get_profile(
        self,
        user_id: UUID,
    ) -> AccountProfile:
        """Возвращает сохранённые или пустые поля."""
        return self.data.get(user_id, AccountProfile())

    async def save_profile(
        self,
        user_id: UUID,
        profile: AccountProfile,
    ) -> AccountProfile:
        """Сохраняет профиль под текущим аккаунтом."""
        self.data[user_id] = profile
        return profile


async def test_profile_requires_session_and_updates_only_current_account(
    dishka_overrides: Callable[[dict[type, object]], None],
) -> None:
    """Проверяет приватность профиля, нормализацию и возможность очистить поле."""
    profiles = MemoryProfiles()
    auth = MemoryAuth()
    other_id = uuid4()
    other_profile = AccountProfile(first_name="Другой")
    profiles.data[other_id] = other_profile
    dishka_overrides({AccountProfiles: profiles, SessionAccounts: auth})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://test",
    ) as client:
        path = "/api/auth/profile"
        assert (await client.get(path)).status_code == 401
        assert (await client.put(path, json={"phone": "+71234567890"})).status_code == 401
        await client.post(
            "/api/auth/login",
            json={"email": "user@example.com", "password": "correct-password"},
        )
        assert (await client.get(path)).json()["phone"] is None
        body = {
            "first_name": " Иван ",
            "last_name": "Иванов",
            "middle_name": "Иванович",
            "phone": "+7 (123) 456-78-90",
            "telegram": "@ivan",
            "max_contact": "https://max.ru/ivan",
        }
        assert (
            await client.put(path, json=body, headers={"origin": "https://evil.example"})
        ).status_code == 403
        assert (await client.put(path, json={**body, "id": str(other_id)})).status_code == 422
        assert (await client.put(path, json={**body, "phone": "1" * 33})).status_code == 422
        template = {"manager_phone": "+71234567890", "manager_email": "manager@example.com"}
        assert (await client.put(path, json={**body, "quote_contacts": template})).status_code == 422
        result = await client.put(path, json=body)
        assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
        assert (await client.get(path)).json() == {**body, "first_name": "Иван"}
        cleared = await client.put(path, json={**body, "telegram": " "})
        assert cleared.json()["telegram"] is None
        assert profiles.data[other_id] == other_profile


@pytest.mark.asyncio
async def test_registration_validation_duplicates_and_origin(
    dishka_overrides: Callable[[dict[type, object]], None],
) -> None:
    """Проверяет регистрацию, повторный адрес, пароль и источник запроса."""
    accounts = MemoryRegistration()
    dishka_overrides({AccountAdministration: accounts})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        body = {"email": "USER@example.com", "password": "long-enough-password"}
        assert (await client.post("/api/auth/register", json=body, headers={"origin": "https://evil"})).status_code == 403
        assert (await client.post("/api/auth/register", json={**body, "password": "short"})).status_code == 422
        assert (await client.post("/api/auth/register", json={**body, "email": "invalid"})).status_code == 422
        result = await client.post("/api/auth/register", json=body)
        assert result.status_code == 201
        assert result.json()["email"] == "user@example.com"
        assert result.headers["cache-control"] == "no-store"
        assert (await client.post("/api/auth/register", json=body)).status_code == 409


def test_password_hashes_are_salted_and_verified():
    first, second = hash_password("long-enough-password"), hash_password("long-enough-password")
    assert first != second
    assert verify_password("long-enough-password", first)
    assert not verify_password("wrong-password", first)
    assert not verify_password("anything", "invalid")
    assert session_hash("a") != "a"


@pytest.mark.asyncio
async def test_login_session_rotation_and_logout(
    monkeypatch: pytest.MonkeyPatch,
    dishka_overrides: Callable[[dict[type, object]], None],
) -> None:
    """Проверяет схемы ответов, заголовки и ротацию сессии через HTTP."""
    auth = MemoryAuth()
    dishka_overrides({UserQuotes: OwnerRepo(uuid4()), SessionAccounts: auth})
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "true")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as client:
        assert (await client.get("/api/auth/me")).status_code == 401
        assert (
            await client.post("/api/quotes", json={"url": "https://auto.ru/"})
        ).status_code == 401
        assert (
            await client.post(
                "/api/auth/login", json={"email": "user@example.com", "password": "wrong"}
            )
        ).status_code == 401
        login = await client.post(
            "/api/auth/login", json={"email": "USER@example.com", "password": "correct-password"}
        )
        assert login.status_code == 200
        assert login.json() == {"id": str(auth.user["id"]), "email": auth.user["email"]}
        assert login.headers["cache-control"] == "no-store"
        cookie = login.headers["set-cookie"].lower()
        assert "httponly" in cookie and "secure" in cookie and "samesite=strict" in cookie
        old_session = client.cookies.get("ast_session")
        profile = await client.get("/api/auth/me")
        assert profile.status_code == 200
        assert profile.json() == {**login.json(), "roles": ["user"], "permissions": []}
        assert profile.headers["cache-control"] == "no-store"
        assert (
            await client.post(
                "/api/auth/login",
                headers={"origin": "https://evil.example"},
                json={"email": "user@example.com", "password": "correct-password"},
            )
        ).status_code == 403
        assert (
            await client.post(
                "/api/auth/login",
                json={"email": "user@example.com", "password": "correct-password"},
            )
        ).status_code == 200
        assert old_session not in auth.sessions
        logout = await client.post("/api/auth/logout")
        assert logout.status_code == 200
        assert logout.json() == {"ok": True}
        assert logout.headers["cache-control"] == "no-store"
        assert not auth.sessions
        assert (await client.get("/api/auth/me")).status_code == 401


@pytest.mark.asyncio
async def test_cannot_read_or_retry_another_users_quote(monkeypatch, dishka_overrides):
    auth = MemoryAuth()
    dishka_overrides({UserQuotes: OwnerRepo(uuid4()), SessionAccounts: auth})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.post(
            "/api/auth/login", json={"email": "user@example.com", "password": "correct-password"}
        )
        quote_id = uuid4()
        assert (await client.get(f"/api/quotes/{quote_id}")).status_code == 404
        assert (await client.get(f"/api/quotes/{quote_id}/pdf")).status_code == 404
        assert (await client.post(f"/api/quotes/{quote_id}/retry")).status_code == 404


async def test_quote_quota_applies_to_users_but_not_admins(
    dishka_overrides: Callable[[dict[type, object]], None],
) -> None:
    """Отображает отказ по квоте для пользователя и пропускает администратора."""
    auth = MemoryAuth()
    repo = SimpleNamespace(
        create=AsyncMock(side_effect=QuoteQuotaExceeded),
        retry=AsyncMock(side_effect=QuoteQuotaExceeded),
        owned_by=AsyncMock(return_value=True),
    )
    dishka_overrides({UserQuotes: repo, SessionAccounts: auth})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://test",
    ) as client:
        await client.post(
            "/api/auth/login",
            json={"email": "user@example.com", "password": "correct-password"},
        )
        now = datetime.now(UTC)
        url = "https://auto.drom.ru/toyota/camry/12345678.html"
        quote = Quote(uuid4(), url, "drom", Status.QUEUED, 1, now, now)
        retry_url = f"/api/quotes/{quote.id}/retry"
        assert (await client.post("/api/quotes", json={"url": url})).status_code == 429
        assert (await client.post(retry_url)).status_code == 429
        assert repo.create.await_args.kwargs["enforce_daily_limit"] is True
        assert repo.retry.await_args.kwargs["quota_user_id"] == auth.user["id"]

        auth.sessions[client.cookies["ast_session"]]["roles"].append("admin")
        for operation in (repo.create, repo.retry):
            operation.side_effect = None
            operation.return_value = quote
        assert (await client.post("/api/quotes", json={"url": url})).status_code == 202
        assert (await client.post(retry_url)).status_code == 202
        assert repo.create.await_args.kwargs["enforce_daily_limit"] is False
        assert repo.retry.await_args.kwargs["quota_user_id"] is None


async def test_quote_quota_shows_remaining_for_current_account(
    dishka_overrides: Callable[[dict[type, object]], None],
) -> None:
    """Проверяет доступ к остатку квоты, её исчерпание и отсутствие лимита у администратора."""
    auth = MemoryAuth()
    repo = SimpleNamespace(get_daily_usage=AsyncMock(return_value=4))
    dishka_overrides({UserQuotes: repo, SessionAccounts: auth})
    quota_url = "/api/quotes/quota"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://test",
    ) as client:
        assert (await client.get(quota_url)).status_code == 401
        repo.get_daily_usage.assert_not_awaited()
        await client.post(
            "/api/auth/login",
            json={"email": "user@example.com", "password": "correct-password"},
        )

        response = await client.get(quota_url)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json() == {"limit": DAILY_QUOTE_LIMIT, "remaining": DAILY_QUOTE_LIMIT - 4}
        repo.get_daily_usage.assert_awaited_once_with(auth.user["id"])

        repo.get_daily_usage.return_value = DAILY_QUOTE_LIMIT
        assert (await client.get(quota_url)).json()["remaining"] == 0

        repo.get_daily_usage.reset_mock()
        auth.sessions[client.cookies["ast_session"]]["roles"].append("admin")
        response = await client.get(quota_url)
        assert response.status_code == 200
        assert response.json() is None
        repo.get_daily_usage.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_origin_with_port_and_cross_site_writes(monkeypatch, dishka_overrides):
    auth = MemoryAuth()
    dishka_overrides({UserQuotes: OwnerRepo(uuid4()), SessionAccounts: auth})
    credentials = {"email": "user@example.com", "password": "correct-password"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8080"
    ) as client:
        login = await client.post(
            "/api/auth/login",
            headers={"origin": "http://127.0.0.1:8080", "sec-fetch-site": "same-origin"},
            json=credentials,
        )
        assert login.status_code == 200
        assert (await client.get("/api/auth/me")).status_code == 200

        foreign = {"origin": "http://127.0.0.1:8081", "sec-fetch-site": "same-site"}
        assert (
            await client.post("/api/auth/login", headers=foreign, json=credentials)
        ).status_code == 403
        assert (await client.post("/api/auth/logout", headers=foreign)).status_code == 403
        assert (
            await client.post("/api/quotes", headers=foreign, json={"url": "https://auto.ru/"})
        ).status_code == 403
        assert (
            await client.post(
                "/api/auth/logout",
                headers={"origin": "http://127.0.0.1:8080", "sec-fetch-site": "cross-site"},
            )
        ).status_code == 403
        assert (await client.get("/api/auth/me")).status_code == 200
        assert (
            await client.post("/api/auth/logout", headers={"origin": "http://127.0.0.1:8080"})
        ).status_code == 200


@pytest.mark.asyncio
async def test_permission_check_is_independent_of_role_name() -> None:
    """Разрешает доступ по праву независимо от присвоенной роли."""
    from app.api.dependencies import require_mail_history
    from fastapi import HTTPException

    user: SessionUser = {
        "id": uuid4(),
        "email": "user@example.com",
        "roles": ["admin"],
        "permissions": [],
    }
    with pytest.raises(HTTPException) as denied:
        await require_mail_history(user)
    assert denied.value.status_code == 403
    user.update(roles=["auditor"], permissions=["mail.history.read"])
    assert await require_mail_history(user) is user


@pytest.mark.parametrize(
    ("path", "method", "schema_name", "fields"),
    [
        ("/api/auth/login", "post", "LoginResponse", {"id", "email"}),
        ("/api/auth/me", "get", "SessionUserResponse", {"id", "email", "roles", "permissions"}),
        ("/api/auth/logout", "post", "LogoutResponse", {"ok"}),
    ],
)
def test_auth_openapi_response_schema(
    path: str,
    method: str,
    schema_name: str,
    fields: set[str],
) -> None:
    """Проверяет, что OpenAPI описывает поля ответов авторизации."""
    openapi = app.openapi()
    response = openapi["paths"][path][method]["responses"]["200"]
    assert response["content"]["application/json"]["schema"] == {
        "$ref": f"#/components/schemas/{schema_name}",
    }
    assert set(openapi["components"]["schemas"][schema_name]["properties"]) == fields
