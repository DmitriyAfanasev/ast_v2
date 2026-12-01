import json
from types import SimpleNamespace

import pytest
from app.domain.schemas import CarListing, CarSearchFilters
from app.providers.auto_ru import AutoRuProvider
from app.providers.base import (
    ProviderAccessRestricted,
    ProviderRequestRejected,
    ProviderUnavailable,
)
from app.providers.drom import DromProvider
from app.providers.selenium_pages import SeleniumPageLoader


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_type", [AutoRuProvider, DromProvider])
async def test_default_provider_loads_search_through_selenium(
    monkeypatch: pytest.MonkeyPatch, provider_type: type
) -> None:
    provider = provider_type()
    module = "auto_ru" if provider_type is AutoRuProvider else "drom"
    monkeypatch.setattr(
        f"app.providers.{module}.get_settings", lambda: SimpleNamespace(
            marketplace_transport="selenium", auto_ru_transport="default"
        )
    )
    calls = []

    async def load(url: str) -> str:
        calls.append(url)
        return "test html"

    def parse(html: str, *args: object, **kwargs: object) -> list[CarListing]:
        assert html == "test html"
        return []

    monkeypatch.setattr(provider._browser, "load", load)
    monkeypatch.setattr(provider, "_parse_listings", parse)
    assert await provider.search(CarSearchFilters(brand="Audi", model="A8")) == []
    assert len(calls) == 1
    assert calls[0].startswith("https://")


@pytest.mark.parametrize(
    ("status", "error"),
    [(200, None), (403, ProviderAccessRestricted), (429, ProviderAccessRestricted),
     (404, ProviderRequestRejected), (503, ProviderUnavailable)],
)
def test_selenium_loader_checks_main_document_status(
    monkeypatch: pytest.MonkeyPatch, status: int, error: type[Exception] | None
) -> None:
    closed = []

    class Driver:
        current_url = "https://auto.drom.ru/audi/a8/"
        page_source = "<html>page</html>"

        def set_page_load_timeout(self, timeout: int) -> None:
            pass

        def get(self, url: str) -> None:
            pass

        def execute_cdp_cmd(self, name: str, params: dict) -> dict:
            return {"frameTree": {"frame": {"id": "main"}}}

        def get_log(self, name: str) -> list[dict]:
            message = {"method": "Network.responseReceived", "params": {
                "type": "Document", "frameId": "main", "response": {"status": status}
            }}
            return [{"message": json.dumps({"message": message})}]

        def quit(self) -> None:
            closed.append(True)

    monkeypatch.setattr(
        "app.providers.selenium_pages.get_settings",
        lambda: SimpleNamespace(avito_browser_headless=True, avito_browser_executable_path=None),
    )
    monkeypatch.setattr("app.providers.selenium_pages.shutil.which", lambda name: None)
    monkeypatch.setattr("app.providers.selenium_pages.Service", lambda **kwargs: None)
    monkeypatch.setattr("app.providers.selenium_pages.webdriver.Chrome", lambda **kwargs: Driver())
    loader = SeleniumPageLoader(host="auto.drom.ru", label="Drom")
    if error:
        with pytest.raises(error):
            loader._load("https://auto.drom.ru/audi/a8/")
    else:
        assert loader._load("https://auto.drom.ru/audi/a8/") == "<html>page</html>"
    assert closed == [True]
