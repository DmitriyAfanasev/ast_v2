"""Открывает страницу поиска Auto.ru для ручной диагностики в браузере."""

import argparse
import asyncio
from urllib.parse import urlsplit

from app.providers.playwright_pages import is_access_challenge
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

DEFAULT_URL = "https://auto.ru/rossiya/cars/zeekr/all/"


def parse_arguments() -> argparse.Namespace:
    """Принимает адрес Auto.ru и необязательные параметры браузера."""
    parser = argparse.ArgumentParser(description="Открыть поиск Auto.ru в видимом браузере")
    parser.add_argument("url", nargs="?", default=DEFAULT_URL, help="HTTPS-адрес страницы Auto.ru")
    parser.add_argument(
        "--channel",
        default="msedge",
        help="Браузер Playwright: msedge, chrome или chromium (по умолчанию msedge)",
    )
    args = parser.parse_args()
    parts = urlsplit(args.url)
    if parts.scheme != "https" or parts.hostname != "auto.ru" or parts.username or parts.password:
        parser.error("Укажите HTTPS-адрес на auto.ru без учётных данных")
    return args


async def inspect_page(args: argparse.Namespace) -> None:
    """Открывает браузер и ждёт закрытия окна пользователем."""
    print(
        "Браузер откроется в отдельной временной сессии. Закройте окно для завершения.", flush=True
    )
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            channel=None if args.channel == "chromium" else args.channel,
            headless=False,
        )
        try:
            page = await browser.new_page(locale="ru-RU", service_workers="block")
            try:
                response = await page.goto(args.url, wait_until="domcontentloaded", timeout=30000)
                title = await page.title()
                status = response.status if response else None
                print(f"HTTP: {status}; заголовок: {title}", flush=True)
                if status in {401, 403, 429, 439} or is_access_challenge(title, page.url):
                    print(
                        "Auto.ru запросил проверку доступа. Результат виден в браузере.", flush=True
                    )
            except PlaywrightError as exc:
                print(f"Не удалось загрузить страницу: {type(exc).__name__}", flush=True)
            if not page.is_closed():
                await page.wait_for_event("close", timeout=0)
        finally:
            await browser.close()


def main() -> None:
    """Запускает ручную диагностику; сетевые ошибки не раскрывают настройки прокси."""
    args = parse_arguments()
    try:
        asyncio.run(inspect_page(args))
    except PlaywrightError as exc:
        print(f"Ошибка браузера: {type(exc).__name__}. Проверьте установленный браузер.")
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
