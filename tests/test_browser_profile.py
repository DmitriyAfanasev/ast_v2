"""Проверяет исключительное использование сохраняемого профиля браузера."""

import asyncio
import os
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.providers.base import ProviderUnavailable
from app.providers.browser_profile import detail_timeout, lock_browser_profile, profile_slot
from app.providers.playwright_pages import (
    BrowserStartupError,
    VisibleAutoRuLoader,
    auto_ru_browser_context,
)
from app.providers.selenium_pages import SeleniumPageLoader
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright


@pytest.mark.asyncio
async def test_profile_lock_serializes_and_releases_after_cancellation(tmp_path: Path) -> None:
    """Не допускает одновременного использования и освобождает профиль при отмене."""
    path = str(tmp_path / "profile")
    entered = asyncio.Event()

    async def holder() -> None:
        """Занимает профиль до отмены задачи."""
        async with lock_browser_profile(path):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(holder())
    await entered.wait()
    with pytest.raises(ProviderUnavailable, match="занят"):
        async with lock_browser_profile(path, timeout_seconds=0):
            pytest.fail("Профиль занят")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with lock_browser_profile(path, timeout_seconds=0):
        pass


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="SingletonLock используется в Linux")
async def test_container_lock_recovery_is_exclusive_and_scoped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Снимает только чужую контейнерную ссылку под замком штатного тома."""
    directory = tmp_path / "profile"
    directory.mkdir()
    link = directory / "SingletonLock"
    link.symlink_to("6f2996fa1ad1-7963")
    monkeypatch.setattr("app.providers.browser_profile.socket.gethostname", lambda: "1557f25d892f")
    async with lock_browser_profile(str(directory)):
        assert link.is_symlink()
        monkeypatch.setattr("app.providers.browser_profile._WORKER_PROFILE", directory)
        with pytest.raises(ProviderUnavailable, match="занят"):
            async with lock_browser_profile(str(directory), timeout_seconds=0):
                pytest.fail("Профиль занят")
        assert link.is_symlink()
    async with lock_browser_profile(str(directory)):
        assert not link.is_symlink()
    for owner in ("1557f25d892f-812", "other-host-123", "unexpected"):
        link.symlink_to(owner)
        async with lock_browser_profile(str(directory)):
            assert link.is_symlink()
        link.unlink()
    link.write_text("данные", encoding="utf-8")
    async with lock_browser_profile(str(directory)):
        assert link.read_text(encoding="utf-8") == "данные"


async def test_browser_launch_timeout_is_distinct_from_page_timeout(tmp_path: Path) -> None:
    """Прерывает зависший запуск до дедлайна каталога и освобождает профиль."""
    chromium = MagicMock()
    chromium.launch_persistent_context = AsyncMock(side_effect=PlaywrightTimeoutError("timeout"))
    profile = str(tmp_path / "profile")
    with pytest.raises(BrowserStartupError, match="Chromium не запустился") as error:
        async with auto_ru_browser_context(
            chromium,
            executable_path="chromium",
            args=[],
            proxy=None,
            profile_path=profile,
        ):
            pytest.fail("Браузер не был запущен")
    assert isinstance(error.value.__cause__, PlaywrightTimeoutError)
    assert 0 < chromium.launch_persistent_context.await_args.kwargs["timeout"] < 20_000
    async with lock_browser_profile(profile, timeout_seconds=0):
        pass


@pytest.mark.asyncio
async def test_persistent_context_closed_after_failure(tmp_path: Path) -> None:
    """Закрывает сохраняемый контекст при ошибке обработки страницы."""
    context = MagicMock()
    context.close = AsyncMock()
    chromium = MagicMock()
    chromium.launch_persistent_context = AsyncMock(return_value=context)
    path = str(tmp_path / "profile")
    with pytest.raises(ValueError):
        async with auto_ru_browser_context(
            chromium,
            executable_path="chromium",
            args=[],
            proxy=None,
            profile_path=path,
        ):
            raise ValueError("ошибка")
    context.close.assert_awaited_once()
    async with lock_browser_profile(path, timeout_seconds=0):
        pass


@pytest.mark.asyncio
async def test_profile_cookie_survives_browser_restart(tmp_path: Path) -> None:
    """Сохраняет постоянную cookie между двумя запусками настоящего Chromium."""
    executable = os.getenv("TEST_PROFILE_CHROMIUM")
    if not executable:
        pytest.skip("Для проверки профиля требуется установленный Chromium и графический дисплей")
    path = str(tmp_path / "profile")
    async with async_playwright() as playwright:
        for attempt in range(2):
            async with auto_ru_browser_context(
                playwright.chromium,
                executable_path=executable,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
                proxy=None,
                profile_path=path,
            ) as context:
                if attempt == 0:
                    await context.add_cookies(
                        [
                            {
                                "name": "profile_test",
                                "value": "saved",
                                "domain": "auto.ru",
                                "path": "/",
                                "expires": time.time() + 3600,
                            }
                        ]
                    )
                else:
                    cookies = await context.cookies("https://auto.ru/")
                    assert any(
                        cookie["name"] == "profile_test" and cookie["value"] == "saved"
                        for cookie in cookies
                    )


@pytest.mark.asyncio
async def test_profile_wait_preserves_read_timeout(tmp_path: Path) -> None:
    """Ожидание занятого профиля дольше лимита чтения не отменяет полезную работу."""
    path = str(tmp_path / "shared")
    waiting = asyncio.Event()

    async def read_after_release() -> None:
        """После получения доступа проверяет восстановление таймера."""
        async with detail_timeout(0.1):
            waiting.set()
            async with lock_browser_profile(path):
                acquired.set()
                await asyncio.sleep(1)

    acquired = asyncio.Event()
    async with lock_browser_profile(path):
        reader = asyncio.create_task(read_after_release())
        await waiting.wait()
        await asyncio.sleep(0.15)
    with pytest.raises(TimeoutError):
        await reader
    assert acquired.is_set()


async def test_missing_navigation_response_is_reported_as_unavailable() -> None:
    """Навигация без HTTP-ответа сообщает о недоступности источника."""
    url = "https://auto.ru/cars/"
    context = AsyncMock()
    page = context.new_page.return_value
    page.goto.return_value = None
    page.title.return_value = ""
    page.url = url
    guard = SeleniumPageLoader(host="auto.ru", label="Auto.ru")
    with pytest.raises(ProviderUnavailable, match="недоступен"):
        await VisibleAutoRuLoader()._load_page(context, guard, url, set())


async def test_profile_wait_respects_external_cancellation() -> None:
    """Общий срок подбора действует во время ожидания и не освобождает чужой профиль."""
    lock = asyncio.Lock()
    async with lock:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05), detail_timeout(1), profile_slot(lock):
                pytest.fail("Занятый профиль недоступен")
        assert lock.locked()
    async with profile_slot(lock):
        assert lock.locked()
