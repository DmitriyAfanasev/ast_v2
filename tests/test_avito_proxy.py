from types import SimpleNamespace

import pytest
from app.providers import avito, avito_browser
from app.providers.avito_proxy import playwright_proxy
from app.providers.base import ProviderAccessRestricted, ProviderUnavailable
from pydantic import SecretStr

LISTING_URL = "https://www.avito.ru/moskva/avtomobili/toyota_camry_1234567890"


def test_proxy_credentials_are_decoded_and_not_in_server_url():
    value = SecretStr("http://user%40name:pa%3Ass@proxy.example:1234")
    assert playwright_proxy(value) == {
        "server": "http://proxy.example:1234", "username": "user@name", "password": "pa:ss"
    }
    assert playwright_proxy(None) is None
    assert playwright_proxy(SecretStr("")) is None
    assert playwright_proxy(SecretStr("socks5://user:pass@proxy.example:1234")) == {
        "server": "socks5://proxy.example:1234", "username": "user", "password": "pass"
    }


@pytest.mark.parametrize("value", [
    "socks4://user:secret@proxy.example:1234",
    "http://user:secret@proxy.example",
    "http://user:secret@proxy.example:1234/path",
    "http://user:secret@proxy.example:1234?key=secret",
])
def test_invalid_proxy_does_not_expose_credentials(value):
    with pytest.raises(ProviderUnavailable) as error:
        playwright_proxy(SecretStr(value))
    assert "secret" not in str(error.value)


def test_proxy_selects_playwright_only_for_configured_avito(monkeypatch):
    monkeypatch.setattr(avito, "get_settings", lambda: SimpleNamespace(avito_proxy_url=None))
    assert isinstance(avito.AvitoProvider().browser, avito.SeleniumAvitoBrowser)
    monkeypatch.setattr(
        avito, "get_settings",
        lambda: SimpleNamespace(avito_proxy_url=SecretStr("http://proxy.example:1234")),
    )
    assert isinstance(avito.AvitoProvider().browser, avito_browser.PlaywrightAvitoBrowser)


@pytest.mark.asyncio
async def test_playwright_receives_authenticated_proxy_and_closes(monkeypatch):
    captured = {}

    class Context:
        async def add_init_script(self, script):
            pass

        def set_default_timeout(self, timeout):
            pass

        async def route(self, pattern, handler):
            pass

    class Browser:
        async def new_context(self, **kwargs):
            return Context()

        async def close(self):
            captured["closed"] = True

    class Chromium:
        async def launch(self, **kwargs):
            captured.update(kwargs)
            return Browser()

    class Playwright:
        async def __aenter__(self):
            return SimpleNamespace(chromium=Chromium())

        async def __aexit__(self, *args):
            pass

    monkeypatch.setattr(avito_browser, "async_playwright", Playwright)
    monkeypatch.setattr(avito_browser, "get_settings", lambda: SimpleNamespace(
        avito_proxy_url=SecretStr("http://user:pass@proxy.example:1234"),
        avito_browser_headless=True, avito_browser_executable_path=None,
        avito_browser_action_timeout_ms=1000,
    ))
    async with avito_browser.open_browser():
        assert captured["proxy"] == {
            "server": "http://proxy.example:1234", "username": "user", "password": "pass"
        }
    assert captured["closed"]


@pytest.mark.asyncio
async def test_avito_429_stops_browser_request():
    class Page:
        calls = 0

        async def goto(self, *args, **kwargs):
            self.calls += 1
            return SimpleNamespace(status=429)

    page = Page()
    with pytest.raises(ProviderAccessRestricted):
        await avito_browser.load_page(page, LISTING_URL, detail=True)
    assert page.calls == 1


@pytest.mark.asyncio
async def test_playwright_rejects_authenticated_socks_proxy_without_direct_fallback(monkeypatch):
    monkeypatch.setattr(avito_browser, "get_settings", lambda: SimpleNamespace(
        avito_proxy_url=SecretStr("socks5://user:pass@proxy.example:1234"),
    ))
    with pytest.raises(ProviderUnavailable, match="SOCKS5"):
        async with avito_browser.open_browser():
            pytest.fail("Authenticated SOCKS5 must not silently fall back to a direct connection")


