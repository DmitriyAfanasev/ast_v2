"""Проверяет сохранение снимков страниц при ошибках браузера."""

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.core.config import Settings
from app.domain.errors import InvalidListing
from app.providers.base import ProviderAccessRestricted, ProviderUnavailable
from app.providers.browser_diagnostics import log_search_request
from app.providers.browser_pages import BrowserPageLoader
from app.providers.playwright_pages import AutoRuPage, VisibleAutoRuLoader


async def test_playwright_saves_page_before_context_closes_on_parse_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Ошибка разбора сохраняет PNG и остаётся исходным исключением."""
    settings = Settings(browser_error_screenshot_dir=str(tmp_path))
    monkeypatch.setattr("app.providers.browser_diagnostics.get_settings", lambda: settings)
    monkeypatch.setattr("app.providers.playwright_pages.get_settings", lambda: settings)
    closed = False

    class Page:
        first = None

        def get_by_text(self, text: str, *, exact: bool) -> object:
            assert text == "Все фильтры" and exact
            self.first = self
            return self

        async def is_visible(self) -> bool:
            return True

        async def click(self, *, timeout: int) -> None:
            self.expanded = True

        async def screenshot(
            self,
            *,
            path: str,
            timeout: int,
            full_page: bool,
        ) -> None:
            assert not closed
            assert self.expanded and full_page
            Path(path).write_bytes(b"screenshot")

    context = SimpleNamespace(pages=[Page()])

    @asynccontextmanager
    async def browser_context(*args, **kwargs):
        nonlocal closed
        try:
            yield context
        finally:
            closed = True

    @asynccontextmanager
    async def playwright():
        yield SimpleNamespace(chromium=object())

    async def load_page(*args, **kwargs):
        return AutoRuPage(html="<h1>Неизвестная страница</h1>", catalog_specs={})

    def reject_page(page: AutoRuPage) -> None:
        raise InvalidListing("неизвестная разметка")

    monkeypatch.setattr("app.providers.playwright_pages.async_playwright", playwright)
    monkeypatch.setattr("app.providers.playwright_pages.auto_ru_browser_context", browser_context)
    monkeypatch.setattr(VisibleAutoRuLoader, "_load_page", load_page)
    with pytest.raises(InvalidListing):
        await VisibleAutoRuLoader().load("https://auto.ru/", validate=reject_page)
    assert closed
    assert len(list(tmp_path.glob("auto_ru-*.png"))) == 1


async def test_playwright_screenshot_failure_preserves_original_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Недоступность файла снимка не скрывает ошибку поиска."""
    monkeypatch.setattr(
        "app.providers.browser_diagnostics.get_settings",
        lambda: Settings(browser_error_screenshot_dir=str(tmp_path)),
    )

    class Page:
        def get_by_text(self, text: str, *, exact: bool) -> object:
            return SimpleNamespace(first=self)

        async def is_visible(self) -> bool:
            return False

        async def screenshot(
            self,
            *,
            path: str,
            timeout: int,
            full_page: bool,
        ) -> None:
            raise OSError("disk error")

    await VisibleAutoRuLoader()._save_error_screenshot(SimpleNamespace(pages=[Page()]))
    assert not list(tmp_path.iterdir())


async def test_successful_search_does_not_save_screenshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Закрывает сессию на границе лимита и продолжает поиск без снимков ошибок."""
    settings = Settings(browser_error_screenshot_dir=str(tmp_path), browser_session_max_pages=2)
    monkeypatch.setattr("app.providers.browser_diagnostics.get_settings", lambda: settings)
    monkeypatch.setattr("app.providers.playwright_pages.get_settings", lambda: settings)

    class Page:
        def get_by_text(self, text: str, *, exact: bool) -> object:
            return SimpleNamespace(first=self)

        async def is_visible(self) -> bool:
            return False

        async def screenshot(
            self,
            *,
            path: str,
            timeout: int,
            full_page: bool,
        ) -> None:
            Path(path).write_bytes(b"screenshot")

    lifecycle: list[str] = []

    @asynccontextmanager
    async def browser_context(*args, **kwargs):
        lifecycle.append("open")
        yield SimpleNamespace(pages=[Page()])
        lifecycle.append("closed")

    @asynccontextmanager
    async def playwright():
        yield SimpleNamespace(chromium=object())

    async def load_page(*args, **kwargs):
        return AutoRuPage(html="<html></html>", catalog_specs={})

    monkeypatch.setattr("app.providers.playwright_pages.async_playwright", playwright)
    monkeypatch.setattr("app.providers.playwright_pages.auto_ru_browser_context", browser_context)
    monkeypatch.setattr(VisibleAutoRuLoader, "_load_page", load_page)
    loader = VisibleAutoRuLoader()
    async with loader.batch():
        await loader.load("https://auto.ru/")
        assert lifecycle == ["open"]
        await loader.load("https://auto.ru/cars/")
        assert lifecycle == ["open", "closed"]
        await loader.load("https://auto.ru/cars/new/")
    assert lifecycle == ["open", "closed", "open", "closed"]
    assert not list(tmp_path.iterdir())


def test_search_log_includes_filters_without_unknown_query_parameters(caplog) -> None:
    """Журнал содержит параметры площадки, но не посторонние параметры URL."""
    with caplog.at_level(logging.INFO):
        log_search_request("auto_ru", "https://auto.ru/cars/?power_from=476&token=secret")
    assert "power_from" in caplog.text and "476" in caplog.text
    assert "secret" not in caplog.text


@pytest.mark.parametrize(
    ("status", "error"),
    [(200, InvalidListing), (403, ProviderAccessRestricted), (None, ProviderUnavailable)],
)
async def test_browser_saves_before_quit_when_parsing_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    status: int | None,
    error: type[Exception],
) -> None:
    """Сохраняет экран Дрома до закрытия, различая отказ в доступе и ошибку разбора."""
    settings = Settings(browser_error_screenshot_dir=str(tmp_path))
    monkeypatch.setattr("app.providers.browser_diagnostics.get_settings", lambda: settings)
    monkeypatch.setattr("app.providers.browser_pages.get_settings", lambda: settings)
    browser = AsyncMock()
    page = browser.new_page.return_value
    page.url = "https://auto.drom.ru/"
    page.goto.return_value = SimpleNamespace(status=status) if status is not None else None
    page.content.return_value = "<h1>Неизвестная страница</h1>"
    manager = MagicMock()
    manager.__aenter__.return_value.chromium.launch = AsyncMock(return_value=browser)
    monkeypatch.setattr("app.providers.browser_pages.async_playwright", lambda: manager)

    async def screenshot(*, path: str, timeout: int) -> None:
        """Записывает снимок только до завершения сессии."""
        assert not browser.close.await_count
        Path(path).write_bytes(b"screenshot")

    def reject_html(html: str) -> None:
        """Имитирует отказ парсера при неизвестной разметке."""
        raise InvalidListing("неизвестная разметка")

    page.screenshot.side_effect = screenshot
    with pytest.raises(error) as failure:
        await BrowserPageLoader(host="auto.drom.ru", label="Drom").load(
            page.url,
            validate=reject_html,
        )
    if status is None:
        assert type(failure.value) is ProviderUnavailable
    browser.close.assert_awaited_once()
    assert len(list(tmp_path.glob("drom-*.png"))) == 1
