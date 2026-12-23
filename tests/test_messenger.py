"""Проверки разделения доступа и доставки команд центра переписки."""

import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from app.accounts.models import SessionUser
from app.accounts.ports import SessionAccounts
from app.api.main import app
from app.api.routers.messenger import Bridge
from app.core.security import COOKIE_NAME
from app.domain.errors import AccessDenied, InvalidListing, StateConflict
from app.messenger import bridge as bridge_module
from app.messenger.__main__ import server_origin
from app.messenger.protocol import Command, Site, Snapshot
from app.messenger.sites import BrowserSettings, listing_url
from fastapi import status

ROOT = "/api/messenger"


async def test_messenger_through_local_nginx() -> None:
    """Обнаруживает цикл добавления и удаления слеша между Nginx и API."""
    port = os.getenv("TEST_MESSENGER_WEB_PORT")
    if not port:
        pytest.skip("Для проверки Nginx требуется локальный TEST_MESSENGER_WEB_PORT")
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{int(port)}",
        trust_env=False,
        follow_redirects=False,
    ) as client:
        response = await client.get(ROOT)
        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert response.headers["content-type"].startswith("application/json")


def test_isolated_browsers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Реквизиты одного прокси не должны попасть в окружение остальных браузеров."""
    monkeypatch.setenv(
        "MESSENGER_PROXIES",
        '{"auto_ru":{"server":"http://127.0.0.1:8123","username":"test","password":"private"}}',
    )
    monkeypatch.setenv("MESSENGER_DISPLAYS", '{"auto_ru":":2","avito":":1"}')
    monkeypatch.chdir(tmp_path)
    settings = BrowserSettings()
    assert settings.proxies[Site.AUTO_RU].options()["password"] == "private"
    assert Site.AVITO not in settings.proxies
    assert "private" not in repr(settings)
    for site, display in ((Site.AUTO_RU, ":2"), (Site.AVITO, ":1")):
        env = settings.browser_env(site)
        assert env and env["DISPLAY"] == display
        assert "MESSENGER_PROXIES" not in env


class Accounts:
    """Различает двух операторов и пользователя без прав по тестовым cookie."""

    async def get_user(self, token: str) -> SessionUser:
        """Возвращает владельца сессии из фиксированного набора."""
        return {
            "id": UUID(int=1 if token == "admin" else 2),
            "email": "operator@example.test",
            "roles": ["user" if token == "user" else "admin"],
            "permissions": [],
        }


async def test_private_commands(dishka_overrides: Callable[[dict[type, object]], None]) -> None:
    """Чужая сессия или старый ключ не должны давать доступ к чату даже при смене браузера."""
    dishka_overrides({Bridge: Bridge(), SessionAccounts: Accounts()})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://ast.test",
    ) as client:
        assert (await client.get(ROOT)).status_code == status.HTTP_401_UNAUTHORIZED
        client.cookies.set(COOKIE_NAME, "user")
        assert (await client.post(ROOT + "/pair")).status_code == status.HTTP_403_FORBIDDEN
        client.cookies.set(COOKIE_NAME, "admin")
        assert (
            await client.post(ROOT + "/pair", headers={"origin": "https://foreign.test"})
        ).status_code == status.HTTP_403_FORBIDDEN
        pair = await client.post(ROOT + "/pair")
        assert pair.headers["cache-control"] == "no-store"
        client.cookies.clear()
        linked = await client.post(ROOT + "/agent/claim", json=pair.json())
        key = {"X-Messenger-Key": linked.json()["token"]}
        replay = await client.post(ROOT + "/agent/claim", json=pair.json())
        assert replay.status_code == status.HTTP_403_FORBIDDEN
        assert (await client.get(ROOT, headers=key)).status_code == status.HTTP_401_UNAUTHORIZED
        client.cookies.set(COOKIE_NAME, "other")
        assert not (await client.get(ROOT)).json()["connected"]
        command = {"action": "open", "site": "drom"}
        denied = await client.post(ROOT + "/command", json=command)
        assert denied.status_code == status.HTTP_409_CONFLICT

        client.cookies.set(COOKIE_NAME, "admin")
        pending = asyncio.create_task(client.post(ROOT + "/command", json=command))
        task = await client.post(ROOT + "/agent/next", headers=key)
        assert task.json()["command"]["site"] == "drom"
        body = {"accounts": [{"site": "drom", "state": "login"}]}
        url = ROOT + "/agent/result/" + task.json()["id"]
        assert (
            await client.post(url, json=body, headers=key)
        ).status_code == status.HTTP_204_NO_CONTENT
        result = await pending
        assert result.json()["accounts"][0]["state"] == "login"
        assert result.headers["cache-control"] == "no-store"
        assert (await client.delete(ROOT)).status_code == status.HTTP_204_NO_CONTENT
        stale = await client.post(ROOT + "/agent/next", headers=key)
        assert stale.status_code == status.HTTP_403_FORBIDDEN


async def test_timeout_never_reissues_send(monkeypatch: pytest.MonkeyPatch) -> None:
    """Повторный опрос не выдаёт отправку заново, старый ответ не завершает новую операцию."""
    bridge = Bridge()
    owner = uuid4()
    _, key = bridge.claim(bridge.issue(owner))
    monkeypatch.setattr(bridge_module, "COMMAND_SECONDS", 0.1)
    monkeypatch.setattr(bridge_module, "POLL_SECONDS", 0.02)
    send = Command(action="send", site=Site.AVITO, thread="n", text="Цена?", revision="r")
    waiting = asyncio.create_task(bridge.execute(owner, send))
    job = await bridge.take(key)
    assert job and job.command == send
    assert await bridge.take(key) is None
    with pytest.raises(StateConflict):
        await waiting
    latest = asyncio.create_task(bridge.execute(owner, Command(action="sync")))
    refresh = await bridge.take(key)
    assert refresh
    bridge.finish(key, job.id, Snapshot(accounts=[], notice="Устарело"))
    bridge.finish(key, refresh.id, Snapshot(accounts=[], notice="Обновлено"))
    assert (await latest).notice == "Обновлено"
    bridge.disconnect(owner)
    code = bridge.issue(owner)
    monkeypatch.setattr(bridge_module, "monotonic", lambda: float("inf"))
    with pytest.raises(AccessDenied):
        bridge.claim(code)


@pytest.mark.parametrize(
    ("site", "url"),
    [
        (Site.DROM, "https://auto.drom.ru/samara/kia/rio/12345678.html"),
        (Site.AUTO_RU, "https://auto.ru/cars/used/sale/kia/rio/12345678-abcdef/"),
        (Site.AVITO, "https://www.avito.ru/samara/avtomobili/kia_rio_12345678"),
    ],
)
def test_open_only_car_listing(site: Site, url: str) -> None:
    """Команда рабочего места не должна открывать произвольный адрес или домен двойника."""
    assert listing_url(site, url + "?utm_source=test") == url
    with pytest.raises(InvalidListing):
        listing_url(site, url.replace(".ru/", ".ru.example.test/"))
    with pytest.raises(InvalidListing):
        listing_url(site, url.split(".ru/")[0] + ".ru/logout")
    with pytest.raises(ValueError):
        server_origin("http://remote.example.org")
