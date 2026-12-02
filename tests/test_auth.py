from uuid import uuid4

import httpx
import pytest
from app.api.injection import get_auth, get_repo
from app.api.main import app
from app.core.security import hash_password, session_hash, verify_password


def injected(value):
    async def dependency():
        return value

    return dependency


class MemoryAuth:
    def __init__(self):
        self.user = {"id": uuid4(), "email": "user@example.com"}
        self.sessions = {}
        self.counter = 0

    async def authenticate(self, email, password):
        return (
            self.user
            if email.lower().strip() == self.user["email"] and password == "correct-password"
            else None
        )

    async def create_session(self, user_id, old_session=None):
        if old_session:
            self.sessions.pop(old_session, None)
        self.counter += 1
        session = f"session-{self.counter}"
        self.sessions[session] = self.user
        return session

    async def get_user(self, session):
        return self.sessions.get(session)

    async def delete_session(self, session):
        self.sessions.pop(session, None)


class OwnerRepo:
    def __init__(self, owner):
        self.owner = owner

    async def owned_by(self, quote_id, user_id):
        return user_id == self.owner

    async def get(self, quote_id):
        return None


def test_password_hashes_are_salted_and_verified():
    first, second = hash_password("long-enough-password"), hash_password("long-enough-password")
    assert first != second
    assert verify_password("long-enough-password", first)
    assert not verify_password("wrong-password", first)
    assert not verify_password("anything", "invalid")
    assert session_hash("a") != "a"


@pytest.mark.asyncio
async def test_login_session_rotation_and_logout(monkeypatch):
    auth = MemoryAuth()
    monkeypatch.setitem(app.dependency_overrides, get_repo, injected(OwnerRepo(uuid4())))
    monkeypatch.setitem(app.dependency_overrides, get_auth, injected(auth))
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
        cookie = login.headers["set-cookie"].lower()
        assert "httponly" in cookie and "secure" in cookie and "samesite=strict" in cookie
        old_session = client.cookies.get("ast_session")
        assert (await client.get("/api/auth/me")).json()["email"] == "user@example.com"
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
        assert (await client.post("/api/auth/logout")).status_code == 200
        assert not auth.sessions
        assert (await client.get("/api/auth/me")).status_code == 401


@pytest.mark.asyncio
async def test_cannot_read_or_retry_another_users_quote(monkeypatch):
    auth = MemoryAuth()
    monkeypatch.setitem(app.dependency_overrides, get_repo, injected(OwnerRepo(uuid4())))
    monkeypatch.setitem(app.dependency_overrides, get_auth, injected(auth))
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


@pytest.mark.asyncio
async def test_same_origin_with_port_and_cross_site_writes(monkeypatch):
    auth = MemoryAuth()
    monkeypatch.setitem(app.dependency_overrides, get_repo, injected(OwnerRepo(uuid4())))
    monkeypatch.setitem(app.dependency_overrides, get_auth, injected(auth))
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
async def test_permission_check_is_independent_of_role_name():
    from app.api.dependencies import require_mail_history
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as denied:
        await require_mail_history({"roles": ["admin"], "permissions": []})
    assert denied.value.status_code == 403
    user = {"roles": ["auditor"], "permissions": ["mail.history.read"]}
    assert await require_mail_history(user) is user
