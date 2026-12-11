"""Проверки первого заполнения профиля в собранном интерфейсе без отправки писем."""

import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.async_api import Page, Route, async_playwright, expect

DIST = Path(__file__).resolve().parents[1] / "frontend" / "dist"
ORIGIN = "https://ast.test"


async def enter_workspace(
    page: Page,
    *,
    login: bool,
) -> None:
    """Подтверждает адрес либо выполняет обычный вход и проверяет удаление токена."""
    path = "/auth" if login else "/auth?mode=verify#token=" + "a" * 43
    await page.goto(ORIGIN + path)
    await page.locator('[name="password"]').fill("demo-passphrase")
    if login:
        await page.locator('[name="email"]').fill("demo@example.org")
    else:
        await page.locator('[name="password_confirmation"]').fill("demo-passphrase")
    await page.locator(".auth-form form button").click()
    await expect(page).to_have_url(ORIGIN + "/quote")


@pytest.mark.parametrize("action", ["save", "later", "escape", "load_error", "login"])
async def test_profile_setup_after_confirmation(
    action: str,
) -> None:
    """Открывает форму один раз после подтверждения и проверяет запись только по кнопке."""
    executable = os.getenv("TEST_PROFILE_CHROMIUM")
    if not executable or not (DIST / "index.html").is_file():
        pytest.skip("Нужны TEST_PROFILE_CHROMIUM и сборка npm run build из frontend")
    saves: list[str] = []
    fail_load = action == "load_error"
    user = {"id": "test", "email": "demo@example.org", "roles": [], "permissions": []}

    async def respond(
        route: Route,
    ) -> None:
        """Изолирует браузер от сети и имитирует сбой первой попытки сохранения."""
        nonlocal fail_load
        request = route.request
        url = urlsplit(request.url)
        if url.hostname != "ast.test":
            await route.abort()
        elif url.path == "/api/auth/profile":
            if request.method == "PUT":
                profile = request.post_data_json
                assert isinstance(profile, dict) and isinstance(profile.get("first_name"), str)
                saves.append(profile["first_name"])
                await route.fulfill(status=503 if len(saves) == 1 else 200, json=profile)
            else:
                await route.fulfill(
                    status=503 if fail_load else 200,
                    json={"first_name": saves[-1] if saves else None},
                )
                fail_load = False
        elif url.path in {"/api/auth/login", "/api/auth/me"}:
            await route.fulfill(json=user)
        elif url.path == "/api/auth/confirm-email":
            await route.fulfill(json={"ok": True})
        elif url.path == "/api/quotes":
            await route.fulfill(json={"items": [], "next_cursor": None})
        elif url.path == "/api/quotes/quota":
            await route.fulfill(json={"limit": 5, "remaining": 5})
        elif url.path.startswith("/assets/"):
            await route.fulfill(path=DIST / "assets" / Path(url.path).name)
        elif url.path in {"/auth", "/quote", "/profile"}:
            await route.fulfill(path=DIST / "index.html")
        else:
            await route.abort()

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=executable)
        try:
            page = await browser.new_page()
            if action == "later":
                await page.set_viewport_size({"width": 375, "height": 667})
            await page.route("**/*", respond)
            await enter_workspace(page, login=action == "login")
            dialog = page.get_by_role("dialog")
            if action != "login":
                await expect(dialog).to_be_visible()
                if action == "load_error":
                    await expect(dialog.get_by_role("alert")).to_be_visible()
                else:
                    await dialog.get_by_label("Имя", exact=True).fill("Ирина")
                if action == "save":
                    save = dialog.get_by_role("button", name="Сохранить")
                    await save.click()
                    await expect(dialog.get_by_role("alert")).to_be_visible()
                    await expect(dialog.get_by_label("Имя", exact=True)).to_have_value("Ирина")
                    await save.click()
                elif action == "escape":
                    await page.keyboard.press("Escape")
                else:
                    await dialog.get_by_role("button", name="Заполнить позже").click()
            await expect(page.locator("#quote-url")).to_be_visible()
            await expect(dialog).to_have_count(0)
            assert saves == (["Ирина", "Ирина"] if action == "save" else [])
            await page.reload()
            await expect(page.locator("#quote-url")).to_be_visible()
            await expect(dialog).to_have_count(0)
            await page.get_by_role("link", name="Профиль", exact=True).click()
            await expect(page.get_by_label("Имя", exact=True)).to_have_value(
                "Ирина" if action == "save" else "",
            )
        finally:
            await browser.close()
