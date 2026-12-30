from pathlib import Path
from unittest.mock import MagicMock

import pytest
from app.cli.avito_verify import wait_for_listing
from app.core.config import Settings
from app.domain.errors import InvalidListing, ListingExcluded
from app.providers.avito import (
    AvitoAccessRestricted,
    AvitoProvider,
    route_listing_request,
)
from app.providers.base import (
    ProviderRequestRejected,
    ProviderUnavailable,
)
from patchright.sync_api import Route
from pydantic import SecretStr
from scrapling.engines.toolbelt.custom import Response
from support.avito import CARD, URL, mock_browser_session


@pytest.mark.parametrize(
    ("method", "kind", "target", "allowed"),
    [
        ("GET", "image", "https://www.avito.ru/captcha/bg.png", True),
        ("POST", "fetch", "https://www.avito.ru/web/5/firewallCaptcha/get", True),
        ("POST", "fetch", "https://www.avito.ru/web/3/firewallPow/get", True),
        ("POST", "fetch", "https://www.avito.ru/web/3/firewallPow/verify", True),
        ("GET", "script", "https://gcaptcha4.geetest.com/load?lang=ru", True),
        ("GET", "script", "https://gcaptcha4.geevisit.com/load", True),
        ("GET", "script", "https://gcaptcha4.gsensebot.com/load", True),
        ("GET", "image", "https://static.geetest.com/puzzle/bg.png", True),
        ("GET", "script", "https://static.geevisit.com/v4/bypass.js", True),
        ("GET", "image", "https://example.org/captcha/bg.png", False),
        ("GET", "script", "https://gcaptcha4.geetest.com.example.org/load", False),
        ("GET", "script", "http://gcaptcha4.geetest.com/load", False),
        ("GET", "document", "https://static.geetest.com/puzzle/", False),
        ("GET", "script", "https://gcaptcha4.geetest.com/other", False),
        ("POST", "fetch", "https://www.avito.ru/web/5/firewallCaptcha/other", False),
        ("POST", "fetch", "https://static.geetest.com/web/5/firewallCaptcha/get", False),
        ("POST", "document", "https://www.avito.ru/web/5/firewallCaptcha/get", False),
    ],
)
def test_route_allows_avito_puzzle_resources(
    method: str,
    kind: str,
    target: str,
    allowed: bool,
) -> None:
    """Фильтр пропускает загрузку пазла, сохраняя запрет чужих хостов, переходов и записей."""
    url = "https://www.avito.ru/rossiya/avtomobili?q=BMW+X5"
    route = MagicMock(spec=Route)
    route.request.url = target
    route.request.method = method
    route.request.resource_type = kind
    route_listing_request(route, url)
    assert (route.continue_.called, route.abort.called) == (allowed, not allowed)


async def test_profile_and_proxy_reused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Передаёт один профиль и прокси двум загрузкам и переиспользует браузер."""
    factory = mock_browser_session(monkeypatch, CARD)
    settings = Settings(
        avito_proxy_server="http://proxy.example.org:8080",
        avito_proxy_username="user",
        avito_proxy_password=SecretStr("test"),
        avito_browser_profile_path=tmp_path,
    )
    provider = AvitoProvider(settings)
    try:
        for _ in range(2):
            car = await provider.get_listing_by_url(URL + "?context=x")
            assert car.source_url == URL
        session = factory.return_value
        assert factory.call_count == 1
        assert session.fetch.call_count == 2
        assert all(call.kwargs["page_action"] for call in session.fetch.call_args_list)
        assert session.close.call_count == 0
        assert factory.call_args.kwargs["user_data_dir"] == str(tmp_path)
        assert factory.call_args.kwargs["proxy"] == {
            "server": settings.avito_proxy_server,
            "username": "user",
            "password": "test",
        }
        assert "proxy" not in factory.call_args.kwargs["additional_args"]
        assert factory.call_args.kwargs["retries"] == 1
    finally:
        await provider.aclose()
    factory.return_value.close.assert_called_once()


@pytest.mark.parametrize("proxy_server", ["", "http://proxy.example.org:8080"])
async def test_manual_check_waits_for_card_in_worker_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    proxy_server: str,
) -> None:
    """Ручная проверка ждёт карточку и исключает из прокси только ресурсы GeeTest."""
    factory = mock_browser_session(monkeypatch, "<title>Доступ ограничен</title>", 429)
    session = factory.return_value
    tab = session.context.new_page.return_value
    tab.url = URL
    tab.content.return_value = CARD
    settings = Settings(
        avito_proxy_server=proxy_server,
        avito_proxy_username="user",
        avito_proxy_password=SecretStr("test"),
        avito_browser_profile_path=tmp_path,
        avito_wayland=True,
    )
    provider = AvitoProvider(settings)
    try:
        car = await provider.get_listing_by_url(URL + "?context=x", manual_check=wait_for_listing)
    finally:
        await provider.aclose()
    assert car.model == "DBX"
    assert factory.call_args.kwargs["headless"] is False
    assert factory.call_args.kwargs["user_data_dir"] == str(tmp_path)
    assert "--ozone-platform=wayland" in factory.call_args.kwargs["extra_flags"]
    proxy = factory.call_args.kwargs["additional_args"].get("proxy")
    if proxy_server:
        assert proxy["server"] == proxy_server
        assert (proxy["username"], proxy["password"]) == ("user", "test")
        assert set(proxy["bypass"].split(",")) == {
            "gcaptcha4.geetest.com",
            "gcaptcha4.geevisit.com",
            "gcaptcha4.gsensebot.com",
            "static.geetest.com",
            "static.geevisit.com",
        }
    else:
        assert proxy is None
    tab.goto.assert_called_once_with(URL, wait_until="commit", timeout=45_000)
    tab.locator.return_value.first.wait_for.assert_called_once_with(
        state="visible", timeout=180_000
    )
    session.fetch.assert_not_called()
    session.close.assert_called_once()


async def test_manual_check_rejects_another_page(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Переход на другое объявление не подтверждает доступ к исходному автомобилю."""
    factory = mock_browser_session(monkeypatch, CARD)
    tab = factory.return_value.context.new_page.return_value
    tab.url = URL.replace("8219686430", "8219686431")
    settings = Settings(avito_proxy_server="", avito_browser_profile_path=tmp_path)
    provider = AvitoProvider(settings)
    try:
        with pytest.raises(InvalidListing, match="другая карточка"):
            await provider.get_listing_by_url(URL, manual_check=wait_for_listing)
    finally:
        await provider.aclose()
    tab.content.assert_not_called()
    factory.return_value.close.assert_called_once()


@pytest.mark.parametrize(
    ("status", "html", "error"),
    [
        (429, "<h1>Ограничение</h1>", AvitoAccessRestricted),
        (439, "<h1>Нужна небольшая проверка браузера</h1>", AvitoAccessRestricted),
        (200, "<title>Доступ ограничен: проблема с IP</title>", AvitoAccessRestricted),
        (404, "<h1>Не найдено</h1>", ProviderRequestRejected),
        (200, "<h1>Объявление не посмотреть</h1><p>Объявление закрыто.</p>", ListingExcluded),
        (503, "<h1>Сервис недоступен</h1>", ProviderUnavailable),
    ],
)
async def test_browser_failures(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    status: int,
    html: str,
    error: type[ProviderUnavailable | ListingExcluded],
) -> None:
    """Различает запрет, удаление и временный отказ до разбора характеристик."""
    factory = mock_browser_session(monkeypatch, html, status)
    provider = AvitoProvider(
        Settings(
            avito_proxy_server="",
            avito_browser_profile_path=tmp_path,
            avito_session_idle_seconds=0,
            browser_headless=True,
        )
    )
    try:
        with pytest.raises(error) as failure:
            await provider.get_listing_by_url(URL)
        assert type(failure.value) is error
        if isinstance(failure.value, AvitoAccessRestricted):
            assert failure.value.status_code == status
            # Первая сессия закрывается, вторая пробует проверку в видимом браузере.
            assert factory.return_value.close.call_count == 2
            assert factory.call_args_list[1].kwargs["headless"] is False
        else:
            factory.return_value.close.assert_called_once()
    finally:
        await provider.aclose()


async def test_restriction_is_solved_in_visible_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """После ограничения проходит проверку в видимом браузере и оставляет его тёплым."""
    factory = mock_browser_session(monkeypatch, CARD)
    session = factory.return_value
    session.fetch.side_effect = [
        Response(URL, "<h1>Ограничение</h1>", 429, "", {}, {}, {}),
        Response(URL, CARD, 200, "", {}, {}, {}),
        Response(URL, CARD, 200, "", {}, {}, {}),
    ]
    settings = Settings(
        avito_proxy_server="",
        avito_browser_profile_path=tmp_path,
        browser_headless=True,
    )
    provider = AvitoProvider(settings)
    try:
        car = await provider.get_listing_by_url(URL)
        assert car.model == "DBX"
        car = await provider.get_listing_by_url(URL)
    finally:
        await provider.aclose()
    assert car.model == "DBX"
    assert [call.kwargs["headless"] for call in factory.call_args_list] == [True, False]
    for call in factory.call_args_list:
        assert call.kwargs["user_data_dir"] == str(tmp_path)
    # Вторая загрузка переиспользует видимую сессию после успешной проверки.
    assert session.fetch.call_count == 3
    assert session.close.call_count == 2


async def test_solved_card_ignores_stale_restriction_status(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """После проверки карточка принимается, даже если статус остался от её страницы."""
    factory = mock_browser_session(monkeypatch, CARD)
    session = factory.return_value
    session.fetch.side_effect = [
        Response(URL, "<h1>Ограничение</h1>", 429, "", {}, {}, {}),
        Response(URL, CARD, 429, "", {}, {}, {}),
    ]
    settings = Settings(
        avito_proxy_server="",
        avito_browser_profile_path=tmp_path,
        avito_session_idle_seconds=0,
        browser_headless=True,
    )
    provider = AvitoProvider(settings)
    try:
        car = await provider.get_listing_by_url(URL)
    finally:
        await provider.aclose()
    assert car.model == "DBX"
