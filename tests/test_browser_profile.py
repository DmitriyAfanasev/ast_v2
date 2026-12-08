"""Проверяет исключительное использование сохраняемого профиля браузера."""

import asyncio
import os
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.providers.base import ProviderUnavailable
from app.providers.browser_profile import lock_browser_profile
from app.providers.playwright_pages import auto_ru_browser_context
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
async def test_persistent_context_closed_after_failure(tmp_path: Path) -> None:
    """Закрывает сохраняемый контекст при ошибке обработки страницы."""
    context = MagicMock()
    context.close = AsyncMock()
    chromium = MagicMock()
    chromium.launch_persistent_context = AsyncMock(return_value=context)
    path = str(tmp_path / "profile")
    with pytest.raises(ValueError):
        async with auto_ru_browser_context(
            chromium, executable_path="chromium", args=[], proxy=None, profile_path=path,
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
                playwright.chromium, executable_path=executable,
                args=["--no-sandbox", "--disable-dev-shm-usage"], proxy=None, profile_path=path,
            ) as context:
                if attempt == 0:
                    await context.add_cookies([{
                        "name": "profile_test", "value": "saved", "domain": "auto.ru",
                        "path": "/", "expires": time.time() + 3600,
                    }])
                else:
                    cookies = await context.cookies("https://auto.ru/")
                    assert any(cookie["name"] == "profile_test" and cookie["value"] == "saved" for cookie in cookies)
