"""Проверки первого заполнения профиля в собранном интерфейсе без отправки писем."""

import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.async_api import Page, Route, async_playwright, expect

DIST = Path(__file__).resolve().parents[1] / "frontend" / "dist"
ORIGIN = "https://ast.test"


async def enter_workspace(page: Page, *, login: bool) -> None:
    """Подтверждает адрес либо выполняет обычный вход и проверяет удаление токена."""
    path = "/auth" if login else "/auth?mode=verify#token=" + "a" * 43
    await page.goto(ORIGIN + path)
    password = page.get_by_label("Пароль", exact=True)
    await password.fill("demo-passphrase")
    await expect(password).to_have_attribute("type", "password")
    await page.get_by_role("button", name="Показать пароль", exact=True).click()
    await expect(password).to_have_attribute("type", "text")
    await expect(password).to_have_value("demo-passphrase")
    await page.get_by_role("button", name="Скрыть пароль", exact=True).click()
    await expect(password).to_have_attribute("type", "password")
    if login:
        await page.locator('[name="email"]').fill("demo@example.org")
    else:
        await page.locator('[name="password_confirmation"]').fill("demo-passphrase")
    await page.locator('.auth-form form button[type="submit"]').click()
    await expect(page).to_have_url(ORIGIN + "/quote")


@pytest.mark.parametrize(
    "action",
    ["save", "later", "escape", "load_error", "login", "telegram", "max"],
)
async def test_profile_setup_after_confirmation(action: str) -> None:
    """Открывает форму один раз после подтверждения и проверяет запись только по кнопке."""
    executable = os.getenv("TEST_PROFILE_CHROMIUM")
    if not executable or not (DIST / "index.html").is_file():
        pytest.skip("Нужны TEST_PROFILE_CHROMIUM и сборка npm run build из frontend")
    messenger = {"telegram": "Telegram", "max": "MAX"}.get(action)
    saves: list[str] = []
    fail_load = action == "load_error"
    user = {"id": "test", "email": "demo@example.org", "roles": [], "permissions": []}

    async def respond(route: Route) -> None:
        """Изолирует браузер от сети и имитирует сбой первой попытки сохранения."""
        nonlocal fail_load
        request = route.request
        url = urlsplit(request.url)
        if url.hostname != "ast.test":
            await route.abort()
        elif url.path == "/api/auth/bots":
            await route.fulfill(json={"telegram": "demo_bot", "max": "demo_max_bot"})
        elif url.path == "/api/auth/bot-login":
            assert request.post_data_json == {"code": "x" * 24}
            await route.fulfill(json={"ok": True})
        elif url.path == "/api/auth/access":
            await route.fulfill(
                json={
                    "methods": ["email", action if messenger else "telegram"],
                    "events": [
                        {
                            "method": action if messenger else "telegram",
                            "action": "login",
                            "created_at": "2026-01-15T12:30:00Z",
                        },
                    ],
                },
            )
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
            await page.context.route("**/*", respond)
            if messenger:
                await page.goto(ORIGIN + "/auth")
                link = page.get_by_role("link", name=f"Войти через {messenger}")
                expected = (
                    "https://t.me/demo_bot?start=login"
                    if action == "telegram"
                    else "https://max.ru/demo_max_bot?start=login"
                )
                await expect(link).to_have_attribute("href", expected)
                async with page.expect_popup() as popup:
                    await link.click()
                await (await popup.value).close()
                heading = page.get_by_role("heading", name=f"Вход через {messenger}")
                await expect(heading).to_be_visible()
                await page.get_by_label("Одноразовый код").fill("x" * 24)
                await page.get_by_role("button", name="Войти", exact=True).click()
                await expect(page).to_have_url(ORIGIN + "/quote")
            else:
                await enter_workspace(page, login=action == "login")
            dialog = page.get_by_role("dialog")
            if action != "login" and not messenger:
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
            await expect(page.get_by_role("link", name="Пользователи", exact=True)).to_have_count(0)
            assert saves == (["Ирина", "Ирина"] if action == "save" else [])
            await page.reload()
            await expect(page.locator("#quote-url")).to_be_visible()
            await expect(dialog).to_have_count(0)
            await page.get_by_role("link", name="Профиль", exact=True).click()
            if messenger:
                await expect(page.get_by_text(f"Вход на сайт · {messenger}")).to_be_visible()
            await expect(page.get_by_label("Имя", exact=True)).to_have_value(
                "Ирина" if action == "save" else "",
            )
        finally:
            await browser.close()


async def test_guest_navigation_and_password_recovery() -> None:
    """Проверяет доступные гостю действия и смену пароля без отправки письма."""
    executable = os.getenv("TEST_PROFILE_CHROMIUM")
    if not executable or not (DIST / "index.html").is_file():
        pytest.skip("Нужны TEST_PROFILE_CHROMIUM и сборка npm run build из frontend")
    email = "demo@example.org"
    token = "b" * 43
    expected_password = "new-safe-passphrase"
    writes: list[tuple[str, dict[str, str]]] = []

    async def respond(route: Route) -> None:
        """Перехватывает запросы интерфейса и имитирует API восстановления."""
        request = route.request
        url = urlsplit(request.url)
        if url.hostname != "ast.test":
            await route.abort()
        elif url.path in {"/api/auth/request-password-reset", "/api/auth/reset-password"}:
            payload = request.post_data_json
            assert isinstance(payload, dict)
            writes.append((url.path, payload))
            code = 202 if url.path.endswith("/request-password-reset") else 200
            await route.fulfill(status=code, json={"ok": True})
        elif url.path == "/api/auth/me":
            await route.fulfill(status=401, json={"detail": "Требуется вход"})
        elif url.path.startswith("/assets/") or url.path == "/auto-business-hero.png":
            await route.fulfill(path=DIST / url.path.lstrip("/"))
        elif url.path in {"/", "/auth"}:
            await route.fulfill(path=DIST / "index.html")
        else:
            await route.abort()

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=executable)
        try:
            page = await browser.new_page(viewport={"width": 390, "height": 844})
            await page.route("**/*", respond)
            await page.goto(ORIGIN)
            await expect(page.locator("header a[href='/quote']")).to_have_count(0)
            await page.locator("header a[href='/auth']").click()
            resend = page.get_by_role("button", name="Запросить новую ссылку")
            await expect(resend).to_have_count(0)
            await page.get_by_role("button", name="Регистрация", exact=True).click()
            await expect(resend).to_be_visible()
            await page.get_by_role("button", name="Перейти ко входу").click()
            await page.get_by_role("button", name="Забыли пароль?").click()
            await page.get_by_label("Электронная почта").fill(email)
            await page.get_by_role("button", name="Отправить ссылку").click()
            await expect(page.get_by_role("status")).to_be_visible()

            await page.goto(f"{ORIGIN}/auth?mode=reset#token={token}")
            await page.get_by_label("Пароль", exact=True).fill(expected_password)
            confirmation = page.get_by_label("Повторите пароль")
            await confirmation.fill(expected_password)
            await page.get_by_role("button", name="Показать подтверждение пароля").click()
            await expect(confirmation).to_have_attribute("type", "text")
            await expect(page.get_by_label("Пароль", exact=True)).to_have_attribute(
                "type", "password"
            )
            await page.get_by_role("button", name="Сохранить пароль", exact=True).click()
            await expect(page).to_have_url(ORIGIN + "/auth")
            await expect(page.get_by_role("status")).to_contain_text("Пароль изменён")
            assert writes == [
                ("/api/auth/request-password-reset", {"email": email}),
                ("/api/auth/reset-password", {"token": token, "password": expected_password}),
            ]
        finally:
            await browser.close()


async def test_mobile_workspace_navigation_and_seller_search() -> None:
    """Проверяет узкий экран, смену образца КП и поиск продавца без обращения к рабочей базе."""
    executable = os.getenv("TEST_PROFILE_CHROMIUM")
    if not executable or not (DIST / "index.html").is_file():
        pytest.skip("Нужны TEST_PROFILE_CHROMIUM и сборка npm run build из frontend")
    responses = {
        "/api/auth/me": {
            "id": "test",
            "email": "demo@example.org",
            "roles": ["admin"],
            "permissions": ["mail.history.read"],
        },
        "/api/quotes": {"items": [], "next_cursor": None},
        "/api/quotes/quota": {"limit": 25, "remaining": 10},
        "/api/mail/requests": {
            "items": [{"message_id": "test", "subject": "Подбор", "status": "sent"}],
            "next_cursor": None,
            "requests": 1,
            "sent": 1,
            "needs_attention": 0,
        },
        "/api/mail/seller-exclusions": [
            {"id": "north", "name": "Автоцентр Север", "match_type": "word_prefix"},
            {"id": "south", "name": "Автоцентр Юг", "match_type": "exact"},
        ],
    }

    async def respond(route: Route) -> None:
        """Отдаёт статические файлы и разрешает только чтение тестовых данных."""
        url = urlsplit(route.request.url)
        if url.hostname != "ast.test" or route.request.method != "GET":
            await route.abort()
        elif url.path in responses:
            await route.fulfill(json=responses[url.path])
        elif url.path.startswith("/assets/") or url.path == "/auto-business-hero.png":
            await route.fulfill(path=DIST / url.path.lstrip("/"))
        elif url.path in {"/quote", "/mail", "/seller-exclusions"}:
            await route.fulfill(path=DIST / "index.html")
        else:
            await route.abort()

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=executable)
        try:
            page = await browser.new_page(viewport={"width": 320, "height": 640})
            await page.route("**/*", respond)
            await page.goto(ORIGIN + "/quote")
            await page.get_by_role("button", name="Пример оформления").click()
            sample = page.locator("#sample-page")
            await expect(sample).to_be_visible()
            await expect(sample).to_contain_text("zakaz@avtonds.ru")
            await page.get_by_text("Обезличенное", exact=True).click()
            await expect(sample).not_to_contain_text("avtonds.ru")
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await expect(page.get_by_role("link", name="Пользователи", exact=True)).to_be_visible()
            await page.get_by_role("link", name="Почта", exact=True).click()
            await page.get_by_text("Подбор", exact=True).click()
            await expect(page.get_by_text("Отправленный ответ")).to_be_visible()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await page.get_by_role("link", name="Исключённые продавцы").click()
            await page.get_by_role("searchbox").fill("СЕВЕР")
            await expect(page.get_by_role("listitem")).to_have_count(1)
            await page.get_by_role("button", name="Изменить Автоцентр Север").click()
            name = page.get_by_label("Изменить название продавца")
            await expect(name).to_be_focused()
            await expect(name).to_have_value("Автоцентр Север")
            mode = page.get_by_label("Тип совпадения")
            await expect(mode).to_have_value("word_prefix")
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await page.get_by_role("button", name="Отмена").click()
            await expect(mode).to_have_value("exact")
        finally:
            await browser.close()


async def test_editing_one_quote_preserves_other_equipment_counts() -> None:
    """Сохранение КП обновляет его предупреждение без повторного чтения соседнего PDF."""
    executable = os.getenv("TEST_PROFILE_CHROMIUM")
    if not executable or not (DIST / "index.html").is_file():
        pytest.skip("Нужны Chromium и сборка фронтенда")
    quotes = [
        {
            "id": key,
            "result_key": key + ".pdf",
            "url": f"https://auto.drom.ru/audi/a8/{key}.html",
            "platform": "drom",
            "status": "ready",
            "created_at": "2026-01-01T10:00:00Z",
        }
        for key in ("1", "2")
    ]
    reads = []

    async def respond(route: Route) -> None:
        """Подставляет две готовые заявки и ответы редактора без изменения реальных КП."""
        url = urlsplit(route.request.url)
        if url.hostname != "ast.test":
            await route.abort()
        elif url.path == "/api/auth/me":
            await route.fulfill(
                json={"id": "test", "email": "demo@example.org", "roles": [], "permissions": []},
            )
        elif url.path == "/api/quotes":
            await route.fulfill(json={"items": quotes, "next_cursor": None})
        elif url.path == "/api/quotes/quota":
            await route.fulfill(json={"limit": 25, "remaining": 10})
        elif url.path == "/api/quotes/equipment-warnings":
            reads.append(url.query)
            await route.fulfill(json={"counts": {"1": 0, "2": 3}})
        elif url.path == "/api/quotes/1/equipment":
            options: list[str] = []
            if route.request.method == "PUT":
                payload = route.request.post_data_json
                assert isinstance(payload, dict)
                options = payload["equipment"]
            await route.fulfill(json={"version": "v1", "equipment": options})
        elif url.path == "/quote":
            await route.fulfill(path=DIST / "index.html")
        elif url.path.startswith("/assets/"):
            await route.fulfill(path=DIST / url.path.lstrip("/"))
        else:
            await route.abort()

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=executable)
        try:
            page = await browser.new_page()
            page.set_default_timeout(5000)
            await page.route("**/*", respond)
            await page.goto(ORIGIN + "/quote")
            await expect(page.get_by_text("Оснащение не заполнено")).to_be_visible()
            previous = len(reads)
            await page.get_by_role("button", name="Действия с PDF").first.click()
            await page.get_by_role("button", name="Редактировать оснащение").click()
            await page.get_by_role("dialog").get_by_label("Опции автомобиля").fill("Камера")
            await page.get_by_role("button", name="Сохранить в PDF").click()
            await expect(page.get_by_text("Мало опций · 1 из 8")).to_be_visible()
            await expect(page.get_by_text("Мало опций · 3 из 8")).to_be_visible()
            assert len(reads) == previous
        finally:
            await browser.close()
