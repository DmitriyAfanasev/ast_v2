from types import SimpleNamespace

import pytest
from app.providers import avito_probe_selenium_browser as browser


@pytest.mark.asyncio
@pytest.mark.parametrize("headless", [True, False])
async def test_selenium_uses_configured_browser_and_closes_driver(
    monkeypatch: pytest.MonkeyPatch,
    headless: bool,
) -> None:
    captured = {}

    class Driver:
        def quit(self) -> None:
            captured["closed"] = True

    def create_driver(*, options: object, service: object) -> Driver:
        captured["options"] = options
        captured["service"] = service
        return Driver()

    monkeypatch.setattr(
        browser,
        "get_settings",
        lambda: SimpleNamespace(
            avito_browser_headless=headless,
            avito_browser_executable_path="/test/browser",
        ),
    )
    monkeypatch.setattr(browser.shutil, "which", lambda name: "/test/chromedriver")
    monkeypatch.setattr(
        browser, "Service", lambda *, executable_path, env: SimpleNamespace(path=executable_path)
    )
    monkeypatch.setattr(browser.webdriver, "Chrome", create_driver)
    async with browser.chrome_context():
        assert captured["options"].binary_location == "/test/browser"
        assert ("--headless=new" in captured["options"].arguments) is headless
        assert captured["service"].path == "/test/chromedriver"
    assert captured["closed"] is True
