"""Проверяет ручное подтверждение доступа и учёт результатов без запросов к Авито."""

import logging
import os
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from app.cli.avito_verify import wait_for_listing
from app.core.config import Settings
from app.domain.errors import InvalidListing
from app.providers.avito import AvitoAccessRestricted, AvitoBrowser, AvitoProvider
from app.providers.avito_check.results import CheckResult
from app.providers.avito_check.solver import AvitoCheck
from app.providers.base import ProviderUnavailable
from app.providers.browser_profile import lock_browser_profile
from patchright.sync_api import BrowserContext, Page, Route
from patchright.sync_api import TimeoutError as BrowserTimeout
from scrapling.engines.toolbelt.custom import Response
from scrapling.fetchers import StealthySession
from support.avito import CARD, URL, mock_browser_session


def simulate_check(
    monkeypatch: pytest.MonkeyPatch,
    *,
    automatic: CheckResult = CheckResult.REJECTED,
    html: str = CARD,
) -> tuple[MagicMock, MagicMock]:
    """Возвращает ограничение, выполняет действие во вкладке и отдаёт её итоговое содержимое."""
    factory = mock_browser_session(monkeypatch, "<title>Доступ ограничен</title>", 439)
    session = factory.return_value
    blocked = session.fetch.return_value
    tab = MagicMock(spec=Page)
    tab.url = URL
    tab.locator.return_value.first.locator.return_value.count.return_value = 0
    monkeypatch.setattr(AvitoCheck, "check_page", MagicMock(return_value=automatic))

    def fetch(url: str, *, page_action: Callable[[Page], None]) -> Response:
        """Моделирует поведение Scrapling при ошибке обработчика вкладки."""
        if session.fetch.call_count == 1:
            return blocked
        if session.fetch.call_count == 2:
            try:
                page_action(tab)
            except (InvalidListing, BrowserTimeout):
                pass
        return Response(url, html, 200, "", {}, {}, {})

    session.fetch.side_effect = fetch
    return factory, tab


def create_provider(profile: Path) -> AvitoProvider:
    """Создаёт провайдер с отдельным профилем и тёплой сессией."""
    return AvitoProvider(
        Settings(
            browser_headless=False,
            avito_browser_profile_path=profile,
            avito_session_idle_seconds=300,
        ),
    )


async def test_worker_reuses_confirmed_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Воркер учитывает один успех и использует тот же сеанс для следующей карточки."""
    caplog.set_level(logging.INFO, logger="app.providers.avito_check.results")
    factory, _ = simulate_check(monkeypatch, automatic=CheckResult.SUCCESS)
    provider = create_provider(tmp_path)
    try:
        for _ in range(2):
            assert (await provider.get_listing_by_url(URL)).model == "DBX"
        factory.assert_called_once()
        factory.return_value.close.assert_not_called()
        assert factory.return_value.fetch.call_count == 3
        events = [
            fields
            for record in caplog.records
            if (fields := getattr(record, "event_fields", {})).get("event")
            == "avito_check_finished"
        ]
        assert [(e["check_mode"], e["check_result"]) for e in events] == [
            ("automatic", "success"),
        ]
        assert events[-1]["checks_succeeded"] == 1
        assert events[-1]["checks_failed"] == 0
    finally:
        await provider.aclose()


async def test_card_load_timeout_wins_over_stale_card(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Таймаут исключает ложный успех, сохраняет запрет повтора и освобождает профиль."""
    factory, tab = simulate_check(monkeypatch, automatic=CheckResult.SUCCESS)
    tab.locator.return_value.first.wait_for.side_effect = BrowserTimeout("timeout")
    provider = create_provider(tmp_path)
    try:
        with pytest.raises(AvitoAccessRestricted) as error:
            await provider.get_listing_by_url(URL)
        assert error.value.status_code == 439
        assert isinstance(error.value.__cause__, BrowserTimeout)
        assert provider.browser.check_statistics.counts == {CheckResult.TIMEOUT: 1}
        async with lock_browser_profile(str(tmp_path), timeout_seconds=0):
            factory.return_value.close.assert_called_once()
    finally:
        await provider.aclose()


@pytest.mark.parametrize("reason", [CheckResult.TIMEOUT, CheckResult.REJECTED])
async def test_unattended_worker_never_waits_for_manual_input(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    reason: CheckResult,
) -> None:
    """Старая настройка не включает ручной ввод, а устаревшая карточка не отменяет отказ."""
    monkeypatch.setenv("AVITO_MANUAL_CHECK_TIMEOUT_SECONDS", "45")
    _, tab = simulate_check(monkeypatch, automatic=reason)
    provider = create_provider(tmp_path)
    try:
        with pytest.raises(AvitoAccessRestricted):
            await provider.get_listing_by_url(URL)
        tab.locator.return_value.first.wait_for.assert_not_called()
        assert provider.browser.check_statistics.counts == {reason: 1}
        async with lock_browser_profile(str(tmp_path), timeout_seconds=0):
            assert provider.browser.session is None
    finally:
        await provider.aclose()


async def test_missing_listing_is_not_success(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Исчезновение ограничения без данных автомобиля не подтверждает доступ."""
    simulate_check(monkeypatch, automatic=CheckResult.SUCCESS, html="<title>Главная</title>")
    provider = create_provider(tmp_path)
    try:
        with pytest.raises(InvalidListing):
            await provider.get_listing_by_url(URL)
        assert provider.browser.check_statistics.counts == {CheckResult.INVALID_LISTING: 1}
    finally:
        await provider.aclose()


@pytest.mark.parametrize(
    ("error", "reason"),
    [(BrowserTimeout("timeout"), CheckResult.TIMEOUT), (OSError("ошибка"), CheckResult.LOAD_ERROR)],
)
async def test_manual_browser_failures(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    error: Exception,
    reason: CheckResult,
) -> None:
    """Различает таймаут навигации и ошибку открытия страницы при запуске из CLI."""
    factory = mock_browser_session(monkeypatch, CARD)
    factory.return_value.context.new_page.return_value.goto.side_effect = error
    provider = create_provider(tmp_path)
    try:
        with pytest.raises(ProviderUnavailable):
            await provider.get_listing_by_url(URL, manual_check=wait_for_listing)
        assert provider.browser.check_statistics.counts == {reason: 1}
    finally:
        await provider.aclose()


@pytest.mark.skipif(not os.getenv("TEST_PROFILE_CHROMIUM"), reason="Нужен тестовый Chromium")
async def test_confirmed_session_cookies_in_chrome(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Проверяет cookies после появления карточки в той же вкладке и перезапуска Chrome."""
    monkeypatch.setenv("SCRAPLING_EXECUTABLE_PATH", os.environ["TEST_PROFILE_CHROMIUM"])
    cookies: list[str] = []
    original_open = AvitoBrowser.open_session

    def serve(route: Route) -> None:
        """Подменяет сеть и имитирует отложенное появление карточки после проверки."""
        if route.request.url != URL:
            route.abort()
            return
        cookies.append(route.request.header_value("cookie") or "")
        html = CARD
        if len(cookies) == 1:
            html = "<title>Доступ ограничен</title>"
        elif len(cookies) == 2:
            html = CARD.replace("<body>", '<body style="display:none">').replace(
                "</body>",
                """<script>
                    setTimeout(() => {
                        document.cookie = 'confirmed=yes; Max-Age=600; Path=/; Secure';
                        document.cookie = 'current=yes; Path=/; Secure';
                        document.body.style.display = 'block';
                    }, 300);
                </script></body>""",
            )
        route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)

    def open_test_browser(
        self: AvitoBrowser,
        *,
        headless: bool,
        interactive: bool = False,
    ) -> tuple[StealthySession, BrowserContext]:
        """Открывает тестовый профиль без дисплея с перехватом всех запросов."""
        session, context = original_open(self, headless=True)
        context.route("**/*", serve)
        return session, context

    monkeypatch.setattr(AvitoBrowser, "open_session", open_test_browser)
    monkeypatch.setattr(AvitoCheck, "check_page", MagicMock(return_value=CheckResult.SUCCESS))
    settings = Settings(
        avito_proxy_server="",
        avito_browser_profile_path=tmp_path,
        avito_session_idle_seconds=300,
        browser_headless=False,
    )
    for requests in (2, 1):
        provider = AvitoProvider(settings)
        try:
            for _ in range(requests):
                assert (await provider.get_listing_by_url(URL)).model == "DBX"
        finally:
            await provider.aclose()
    assert cookies[:2] == ["", ""]
    assert set(cookies[2].split("; ")) == {"confirmed=yes", "current=yes"}
    assert cookies[3:] == ["confirmed=yes"]


async def test_visible_profile_error_does_not_retry_restricted_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Сбой запуска видимого окна не превращает ограничение в повторяемую ошибку заявки."""
    factory = mock_browser_session(monkeypatch, "<title>Доступ ограничен</title>", 429)
    visible = MagicMock(context=None)
    factory.side_effect = [factory.return_value, visible]
    provider = AvitoProvider(
        Settings(browser_headless=True, avito_browser_profile_path=tmp_path),
    )
    try:
        with pytest.raises(AvitoAccessRestricted) as error:
            await provider.get_listing_by_url(URL)
        assert error.value.status_code == 429
        assert provider.browser.check_statistics.counts == {CheckResult.LOAD_ERROR: 1}
        visible.close.assert_called_once()
    finally:
        await provider.aclose()
