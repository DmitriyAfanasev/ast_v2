"""Полная проверка API через Nginx и выделенную тестовую базу.

Переменные TEST_NGINX_* должны указывать только на изолированный тестовый стенд:
тест создаёт заявку и выполняет вход от имени двух тестовых пользователей.
"""

import os
from uuid import uuid4

import httpx
import pytest


@pytest.mark.asyncio
async def test_login_and_quote_access_through_nginx():
    base_url = os.getenv("TEST_NGINX_BASE_URL")
    if not base_url:
        pytest.skip("Требуется изолированный тестовый стенд с Nginx")
    credentials = {
        "email": os.environ["TEST_NGINX_USER"],
        "password": os.environ["TEST_NGINX_PASSWORD"],
    }
    other = {
        "email": os.environ["TEST_NGINX_OTHER_USER"],
        "password": os.environ["TEST_NGINX_PASSWORD"],
    }
    origin = {"Origin": base_url, "Sec-Fetch-Site": "same-origin"}
    foreign = {"Origin": "http://attacker.example", "Sec-Fetch-Site": "cross-site"}

    async with (
        httpx.AsyncClient(base_url=base_url) as client,
        httpx.AsyncClient(base_url=base_url) as other_client,
    ):
        assert (await client.get("/api/auth/me")).status_code == 401
        assert (
            await client.post("/api/auth/login", headers=foreign, json=credentials)
        ).status_code == 403
        login = await client.post("/api/auth/login", headers=origin, json=credentials)
        assert login.status_code == 200
        assert "httponly" in login.headers["set-cookie"].lower()
        assert (await client.get("/api/auth/me")).json()["email"] == credentials["email"]
        assert (await client.post("/api/auth/logout", headers=foreign)).status_code == 403

        assert (await client.get("/api/quotes")).json()["items"] == []
        assert (await other_client.get("/api/quotes")).status_code == 401
        quote = await client.post(
            "/api/quotes",
            headers=origin,
            json={
                "url": f"https://auto.drom.ru/toyota/camry/{10_000_000 + uuid4().int % 90_000_000}.html"
            },
        )
        assert quote.status_code == 202
        quote_id = quote.json()["id"]
        second_quote = await client.post(
            "/api/quotes",
            headers=origin,
            json={"url": "https://auto.drom.ru/toyota/camry/12345678.html"},
        )
        assert second_quote.status_code == 202
        history = await client.get("/api/quotes?limit=1")
        assert history.status_code == 200
        assert history.headers["cache-control"] == "no-store"
        page = history.json()
        assert len(page["items"]) == 1 and page["next_cursor"]
        following = (
            await client.get("/api/quotes", params={"limit": 1, "before": page["next_cursor"]})
        ).json()
        assert {page["items"][0]["id"], following["items"][0]["id"]} == {
            quote_id,
            second_quote.json()["id"],
        }
        assert following["next_cursor"] is None
        assert (await client.get("/api/quotes?limit=51")).status_code == 422
        updates = await client.get(
            "/api/quotes/updates", params=[("ids", quote_id), ("ids", second_quote.json()["id"])]
        )
        assert updates.headers["cache-control"] == "no-store"
        assert {item["id"] for item in updates.json()} == {quote_id, second_quote.json()["id"]}
        assert (await client.get(f"/api/quotes/{quote_id}")).status_code == 200
        assert (await client.get(f"/api/quotes/{quote_id}/pdf")).status_code == 409
        assert (
            await other_client.post("/api/auth/login", headers=origin, json=other)
        ).status_code == 200
        assert (await other_client.get("/api/quotes")).json()["items"] == []
        assert (
            await other_client.get("/api/quotes/updates", params={"ids": quote_id})
        ).json() == []
        assert (await other_client.get("/api/quotes", params={"before": quote_id})).json()[
            "items"
        ] == []
        assert (await other_client.get(f"/api/quotes/{quote_id}")).status_code == 404
        assert (await other_client.get(f"/api/quotes/{quote_id}/pdf")).status_code == 404
        assert (
            await other_client.post(f"/api/quotes/{quote_id}/retry", headers=origin)
        ).status_code == 404
        assert (await client.post("/api/auth/logout", headers=origin)).status_code == 200
        assert (await client.get("/api/auth/me")).status_code == 401

        paths = (await client.get("/openapi.json")).json()["paths"]
        assert {"/api/auth/login", "/api/quotes", "/api/platforms", "/health"} <= paths.keys()
