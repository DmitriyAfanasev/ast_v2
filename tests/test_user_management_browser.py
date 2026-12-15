"""Браузерная проверка административного раздела пользователей."""

import asyncio
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.async_api import Route, async_playwright, expect

DIST = Path(__file__).resolve().parents[1] / "frontend" / "dist"


@pytest.mark.parametrize("width", [375, 1440])
async def test_user_management_browser(width: int) -> None:
    """Проверяет профиль, поиск и блокировку с разблокировкой на двух размерах экрана."""
    executable = os.getenv("TEST_PROFILE_CHROMIUM")
    if not executable or not (DIST / "index.html").is_file():
        pytest.skip("Нужны TEST_PROFILE_CHROMIUM и сборка npm run build из frontend")
    user = {
        "id": "target",
        "email": "ivan@example.org",
        "active": True,
        "email_confirmed": True,
        "created_at": "2026-12-01T10:00:00Z",
        "roles": ["user"],
        "quotes_total": 42,
        "quotes_month": 7,
        "profile": {
            "first_name": "Иван",
            "last_name": "Иванов",
            "middle_name": "Иванович",
            "phone": "+79991234567",
            "telegram": "ivan",
            "max_contact": "ivanmax",
        },
    }
    writes: list[bool] = []
    fail_next_write = True
    release_write = asyncio.Event()
    searches: list[str] = []
    parameters: list[dict[str, list[str]]] = []

    async def respond(route: Route) -> None:
        """Отдаёт сборку и изолирует административные операции от рабочей базы."""
        nonlocal fail_next_write
        url = urlsplit(route.request.url)
        if url.hostname != "ast.test":
            await route.abort()
        elif url.path == "/api/auth/me":
            await route.fulfill(
                json={
                    "id": "admin",
                    "email": "admin@example.org",
                    "roles": ["admin"],
                    "permissions": ["mail.history.read"],
                }
            )
        elif url.path == "/api/admin/users/target/access":
            active = route.request.post_data_json["active"]
            if fail_next_write:
                fail_next_write = False
                await route.fulfill(status=503, json={"detail": "Не удалось изменить доступ"})
                return
            if not active:
                await release_write.wait()
            writes.append(active)
            user["active"] = active
            await route.fulfill(json={"active": active})
        elif url.path == "/api/admin/users":
            parameters.append(parse_qs(url.query))
            searches.append(parse_qs(url.query).get("query", [""])[0])
            await route.fulfill(json={"items": [user], "total": 21})
        elif url.path.startswith("/assets/"):
            await route.fulfill(path=DIST / url.path.lstrip("/"))
        elif url.path == "/users":
            await route.fulfill(path=DIST / "index.html")
        else:
            await route.abort()

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=executable)
        try:
            page = await browser.new_page(viewport={"width": width, "height": 900})
            await page.route("**/*", respond)
            await page.goto("https://ast.test/users")
            row = page.get_by_role("button", name="Иванов Иван Иванович", exact=False)
            await expect(row).to_be_visible()
            await expect(row).to_contain_text("ivan@example.org")
            await expect(row.locator("time")).to_be_visible()
            await expect(page.get_by_role("dialog")).to_have_count(0)
            await page.get_by_role("searchbox").fill("Иван")
            await page.get_by_role("button", name="Найти", exact=True).click()
            await expect(row).to_be_visible()
            assert searches[-1] == "Иван"
            await page.get_by_role("button", name="Вперёд", exact=True).click()
            await expect(page.get_by_text("Страница 2 из 2", exact=True)).to_be_visible()
            await expect(row).to_be_visible()
            assert parameters[-1]["offset"] == ["20"]
            await page.get_by_label("Статус аккаунта", exact=True).select_option("true")
            await expect(page.get_by_text("Страница 1 из 2", exact=True)).to_be_visible()
            await expect(row).to_be_visible()
            assert parameters[-1]["offset"] == ["0"]
            assert parameters[-1]["active"] == ["true"]
            await page.get_by_label("Подтверждение почты", exact=True).select_option("true")
            await expect(row).to_be_visible()
            assert parameters[-1]["email_confirmed"] == ["true"]
            await row.click()
            modal = page.get_by_role("dialog", name="Иванов Иван Иванович")
            await expect(modal).to_be_visible()
            await expect(modal.get_by_text("+79991234567", exact=True)).to_be_visible()
            await expect(modal.locator("dd.user-count")).to_have_text(["42", "7"])
            await page.keyboard.press("Escape")
            await expect(modal).to_have_count(0)
            await expect(row).to_be_focused()
            await row.click()
            await modal.get_by_role("button", name="Заблокировать", exact=True).click()
            confirmation = page.get_by_role("dialog", name="Заблокировать пользователя?", exact=True)
            await expect(confirmation).to_be_visible()
            await expect(confirmation.get_by_role("button", name="Отмена")).to_be_focused()
            assert writes == []
            await confirmation.get_by_role("button", name="Отмена").click()
            await expect(confirmation).to_have_count(0)
            assert writes == []
            await expect(modal.get_by_role("button", name="Заблокировать", exact=True)).to_be_focused()
            await modal.get_by_role("button", name="Заблокировать", exact=True).click()
            await page.keyboard.press("Escape")
            await expect(confirmation).to_have_count(0)
            await expect(modal).to_be_visible()
            await modal.get_by_role("button", name="Заблокировать", exact=True).click()
            await page.mouse.click(2, 2)
            await expect(confirmation).to_have_count(0)
            await expect(modal).to_be_visible()
            assert writes == []
            await modal.get_by_role("button", name="Заблокировать", exact=True).click()
            await confirmation.get_by_role("heading").click()
            await expect(confirmation).to_be_visible()
            await confirmation.get_by_role("button", name="Заблокировать", exact=True).click()
            await expect(confirmation.get_by_role("alert")).to_have_text("Не удалось изменить доступ")
            assert writes == []
            await confirmation.get_by_role("button", name="Заблокировать", exact=True).click()
            await expect(confirmation.get_by_role("button", name="Сохраняем…")).to_be_disabled()
            await page.keyboard.press("Escape")
            await expect(confirmation).to_be_visible()
            await page.mouse.click(2, 2)
            await expect(confirmation).to_be_visible()
            release_write.set()
            await expect(confirmation).to_have_count(0)
            await expect(modal.get_by_text("Заблокирован", exact=True)).to_be_visible()
            await modal.get_by_role("button", name="Разблокировать", exact=True).click()
            unblocking = page.get_by_role("dialog", name="Разблокировать пользователя?", exact=True)
            await unblocking.get_by_role("button", name="Разблокировать", exact=True).click()
            await expect(unblocking).to_have_count(0)
            await expect(modal.get_by_text("Активен", exact=True)).to_be_visible()
            assert await modal.evaluate("element => element.scrollWidth <= element.clientWidth")
            await modal.get_by_role("heading").click()
            await expect(modal).to_be_visible()
            await page.mouse.click(2, 2)
            await expect(modal).to_have_count(0)
            assert writes == [False, True]
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()
