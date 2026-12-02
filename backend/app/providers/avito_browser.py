"""Bounded Python Playwright access to public Avito pages."""

import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING
from urllib.parse import urlencode, urlsplit

from playwright.async_api import async_playwright

from app.core.config import get_settings
from app.domain.schemas import CarSearchFilters
from app.domain.urls import validate_public_url
from app.parsers.avito import (
    CHALLENGE,
    REMOVED,
    AvitoDocument,
    ensure_available,
    validate_listing_url,
)
from app.providers.avito_proxy import playwright_proxy
from app.providers.base import ProviderAccessRestricted, ProviderUnavailable

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Page, Route

COLOR_LABELS = {
    "black": "Чёрный",
    "white": "Белый",
    "silver": "Серебряный",
    "grey": "Серый",
    "brown": "Коричневый",
    "blue": "Синий",
    "red": "Красный",
    "green": "Зелёный",
    "beige": "Бежевый",
    "yellow": "Жёлтый",
    "orange": "Оранжевый",
}
DETAIL_SNAPSHOT = r"""() => {
    const title = document.querySelector('h1')?.innerText || '';
    const text = document.body.innerText;
    const start = Math.max(0, text.indexOf(title));
    const tail = text.slice(start);
    const end = tail.search(/\n№\s*\d{8,20}\s*[·\n]/);
    const photos = [...document.querySelectorAll('img')]
        .filter(img => img.getClientRects().length && img.alt.includes(title.split(',')[0]))
        .map(img => img.currentSrc || img.src).slice(0, 30);
    return {title, text: tail.slice(0, end < 0 ? 80000 : end), photos};
}"""
SEARCH_LINKS = """() => [...document.querySelectorAll('h2 a[href]')]
    .filter(a => a.getClientRects().length && a.href.includes('/avtomobili/'))
    .map(a => a.href)"""


def search_url(filters: CarSearchFilters) -> str:
    query = " ".join(value for value in (filters.brand, filters.model) if value)
    return "https://www.avito.ru/all/avtomobili" + ("?" + urlencode({"q": query}) if query else "")


def allowed_browser_request(url: str) -> bool:
    try:
        validate_public_url(url)
        host = urlsplit(url).hostname or ""
        return any(
            host == suffix or host.endswith("." + suffix) for suffix in ("avito.ru", "avito.st")
        )
    except ValueError:
        return False


async def guard_request(route: "Route") -> None:
    request = route.request
    if not allowed_browser_request(request.url) or request.resource_type in {"media", "font"}:
        await route.abort()
        return
    await route.continue_()


INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', {get: () => false});
"""

CHROME_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-infobars",
    "--disable-popup-blocking",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--window-size=1920,1080",
]


@asynccontextmanager
async def open_browser() -> AsyncIterator["BrowserContext"]:
    settings = get_settings()
    proxy = playwright_proxy(settings.avito_proxy_url)
    if proxy and proxy["server"].startswith("socks5://") and proxy.get("username"):
        raise ProviderUnavailable(
            "Playwright не поддерживает SOCKS5 с логином и паролем; нужен HTTP(S)-прокси"
        )
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=settings.avito_browser_headless,
            executable_path=settings.avito_browser_executable_path or None,
            args=CHROME_ARGS,
            **({"proxy": proxy} if proxy is not None else {}),
        )
        try:
            context = await browser.new_context(
                locale="ru-RU",
                service_workers="block",
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1920, "height": 1080},
                screen={"width": 1920, "height": 1080},
                color_scheme="light",
                timezone_id="Europe/Moscow",
                is_mobile=False,
                has_touch=False,
            )
            await context.add_init_script(INIT_SCRIPT)
            context.set_default_timeout(settings.avito_browser_action_timeout_ms)
            await context.route("**/*", guard_request)
            yield context
        finally:
            await browser.close()


async def load_page(page: "Page", url: str, *, detail: bool) -> None:
    response = await page.goto(url, wait_until="domcontentloaded", timeout=25000)
    if response is not None and response.status in {401, 403, 429, 439}:
        raise ProviderAccessRestricted("Авито ограничил доступ или запросил проверку безопасности")
    if response is None or response.status >= 400:
        raise ProviderUnavailable("Авито недоступен или ограничил доступ к странице")
    if not allowed_browser_request(page.url) or urlsplit(page.url).hostname not in {
        "www.avito.ru",
        "avito.ru",
    }:
        raise ProviderUnavailable("Авито перенаправил на недоступную страницу")
    await page.wait_for_function(
        r"""({detail, challenge, removed}) => {
        const text = document.body?.innerText || '';
        const content = document.title + '\n' + text;
        return new RegExp(challenge, 'i').test(content.slice(0, 8000)) ||
            new RegExp(removed, 'i').test(content.slice(0, 2000)) ||
            (document.querySelector('h1') &&
            (detail ? text.includes('Характеристики') :
                document.querySelector('h2 a[href*="/avtomobili/"]') ||
                /ничего не найдено|нет объявлений/i.test(text)));
    }""",
        arg={"detail": detail, "challenge": CHALLENGE.pattern, "removed": REMOVED.pattern},
        timeout=20000,
    )
    ensure_available(await page.title() + "\n" + (await page.locator("body").inner_text())[:8000])


async def set_range(page: "Page", name: str, lower: int | None, upper: int | None) -> None:
    for index, value in enumerate((lower, upper)):
        if value is None:
            continue
        field = (
            page.get_by_role("heading", name=name, exact=True)
            .locator("..")
            .get_by_role("textbox")
            .nth(index)
        )
        old_url = page.url
        await field.fill(str(value))
        await field.press("Tab")
        await page.wait_for_url(lambda url, previous=old_url: str(url) != previous, timeout=15000)


async def apply_filters(page: "Page", filters: CarSearchFilters) -> None:
    await set_range(page, "Год выпуска", filters.year_from, filters.year_to)
    await set_range(page, "Пробег, км", None, filters.max_mileage_km)
    if filters.price_min is not None or filters.price_max is not None:
        await set_range(
            page,
            "Цена, ₽",
            int(filters.price_min) if filters.price_min is not None else None,
            int(filters.price_max) if filters.price_max is not None else None,
        )
    if filters.color in COLOR_LABELS:
        label = COLOR_LABELS[filters.color]
        group = page.get_by_role("heading", name="Цвет", exact=True).locator("..")
        checkbox = group.get_by_role("checkbox", name=re.compile(re.escape(label) + r"$"))
        if not await checkbox.count():
            await group.get_by_role("button", name="Показать ещё", exact=True).click()
        old_url = page.url
        await checkbox.check()
        await page.wait_for_url(lambda url: str(url) != old_url, timeout=15000)
    ensure_available((await page.locator("body").inner_text())[:8000])


async def read_listing(context: "BrowserContext", url: str) -> AvitoDocument:
    page = await context.new_page()
    try:
        await load_page(page, url, detail=True)
        snapshot = await page.evaluate(DETAIL_SNAPSHOT)
        return AvitoDocument(
            url=page.url,
            title=snapshot["title"],
            text=snapshot["text"],
            photos=tuple(snapshot["photos"]),
        )
    finally:
        await page.close()


class PlaywrightAvitoBrowser:
    async def get_listing(self, url: str) -> AvitoDocument:
        url = validate_listing_url(url)
        try:
            async with asyncio.timeout(45), open_browser() as context:
                return await read_listing(context, url)
        except ProviderUnavailable:
            raise
        except Exception as error:
            raise ProviderUnavailable(
                "Не удалось прочитать Авито через Playwright; проверьте браузер и доступ к сайту"
            ) from error

    async def search(self, filters: CarSearchFilters) -> list[AvitoDocument]:
        try:
            async with asyncio.timeout(90), open_browser() as context:
                page = await context.new_page()
                await load_page(page, search_url(filters), detail=False)
                await apply_filters(page, filters)
                # Reload the applied URL so an SPA transition cannot leak stale cards.
                await load_page(page, page.url, detail=False)
                links = await page.evaluate(SEARCH_LINKS)
                urls = []
                for link in links:
                    try:
                        url = validate_listing_url(link)
                    except ValueError:
                        continue
                    if url not in urls:
                        urls.append(url)
                urls = urls[: min(filters.limit, 8)]
                if not urls:
                    text = await page.locator("body").inner_text()
                    ensure_available(text)
                    if re.search(r"ничего не найдено|нет объявлений", text, re.IGNORECASE):
                        return []
                    raise ProviderUnavailable("Изменилась разметка выдачи Авито")
                semaphore = asyncio.Semaphore(2)

                async def read(url: str) -> AvitoDocument:
                    async with semaphore:
                        return await read_listing(context, url)

                # TaskGroup cancels sibling pages on errors before closing their context.
                async with asyncio.TaskGroup() as group:
                    tasks = [group.create_task(read(url)) for url in urls]
                return [task.result() for task in tasks]
        except ExceptionGroup as error:
            for cause in error.exceptions:
                if isinstance(cause, ProviderAccessRestricted):
                    raise cause from error
            raise ProviderUnavailable("Не удалось прочитать карточки Авито") from error
        except ProviderUnavailable:
            raise
        except Exception as error:
            raise ProviderUnavailable(
                "Поиск Авито через Playwright недоступен; попробуйте позже"
            ) from error
