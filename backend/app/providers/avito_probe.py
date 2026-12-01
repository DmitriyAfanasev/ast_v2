"""Local, visible Chrome experiment; no changes to the running bot or personal profile."""

import argparse
import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from app.domain.schemas import CarListing, CarSearchFilters
from app.parsers.avito import ensure_available, parse_avito_listing, validate_listing_url
from app.providers.avito_browser import (
    SEARCH_LINKS,
    apply_filters,
    load_page,
    read_listing,
    search_url,
)
from app.providers.base import ProviderAccessRestricted, ProviderUnavailable, matches
from app.providers.chrome_environment import chrome_environment

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Page

EXPERIMENT_DIR = Path(__file__).resolve().parents[3] / "artifacts" / "avito-chrome"
PROFILE_DIR = EXPERIMENT_DIR / "profile"
REPORT_PATH = EXPERIMENT_DIR / "last-search.json"


class ProbeWindowClosed(Exception):
    """The verification window was closed during the manual pause."""


@asynccontextmanager
async def open_chrome() -> AsyncIterator["BrowserContext"]:
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise ProviderUnavailable(
            "Python Playwright не установлен. Выполните uv sync --frozen."
        ) from None
    PROFILE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    async with async_playwright() as playwright:
        context = await playwright.chromium.launch_persistent_context(
            str(PROFILE_DIR),
            channel="chrome",
            headless=False,
            locale="ru-RU",
            env=dict(chrome_environment()),
        )
        try:
            for origin in ("https://www.avito.ru", "https://avito.ru"):
                await context.grant_permissions(["geolocation"], origin=origin)
            context.set_default_timeout(15000)
            yield context
        finally:
            await context.close()


async def wait_for_user() -> None:
    print(
        "\nОткрылся отдельный Chrome. При необходимости пройдите проверку Авито вручную.\n"
        "Не закрывайте окно: после Enter поиск продолжится в этом же профиле.\n"
        "VPN-расширения вашего основного Chrome в этот профиль не переносятся.",
        flush=True,
    )
    await asyncio.to_thread(input, "Когда страница откроется, нажмите Enter в этом терминале: ")


async def handle_entry_prompts(page: "Page", pause: Callable[[], Awaitable[None]] | None) -> None:
    question = page.get_by_text("Это ваш город?", exact=True)
    popup = question.locator("xpath=ancestor::*[.//*[normalize-space(.)='Изменить']][1]")
    yes = popup.get_by_role("button", name="Да", exact=True)
    confirmation = asyncio.create_task(yes.click(timeout=0))
    try:
        if pause is not None:
            await pause()
            if page.is_closed():
                raise ProbeWindowClosed("Окно Авито закрыто во время ручной проверки")
        # A saved city may suppress the prompt entirely.
        try:
            await asyncio.wait_for(confirmation, timeout=3)
        except TimeoutError:
            pass
    finally:
        confirmation.cancel()
        await asyncio.gather(confirmation, return_exceptions=True)


async def run_probe(
    filters: CarSearchFilters, *, pause: Callable[[], Awaitable[None]] | None = None
) -> list[CarListing]:
    async with open_chrome() as context:
        page = context.pages[0] if context.pages else await context.new_page()
        response = await page.goto(
            "https://www.avito.ru/", wait_until="domcontentloaded", timeout=30000
        )
        print(
            f"Первое открытие: HTTP {response.status if response else 'нет ответа'} · "
            f"{await page.title()}",
            flush=True,
        )
        await handle_entry_prompts(page, pause)
        ensure_available(
            await page.title() + "\n" + (await page.locator("body").inner_text())[:8000]
        )
        await load_page(page, search_url(filters), detail=False)
        await apply_filters(page, filters)
        await load_page(page, page.url, detail=False)
        links = await page.evaluate(SEARCH_LINKS)
        urls: list[str] = []
        for link in links:
            try:
                url = validate_listing_url(link)
            except ValueError:
                continue
            if url not in urls:
                urls.append(url)
        if not urls:
            text = (await page.locator("body").inner_text()).casefold()
            ensure_available(text)
            if "ничего не найдено" in text or "нет объявлений" in text:
                return []
            raise ProviderUnavailable("В выдаче не найдены поддерживаемые карточки Авито")
        results = []
        for url in urls[: min(filters.limit, 8)]:
            car = parse_avito_listing(await read_listing(context, url))
            if matches(car, filters):
                results.append(car)
                print(f"{car.title} · {car.price} ₽\n{car.source_url}", flush=True)
        return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Проверить поиск Авито в видимом Google Chrome")
    parser.add_argument(
        "--no-pause", action="store_true", help="Без ожидания ручного подтверждения"
    )
    parser.add_argument("--brand", default="Toyota")
    parser.add_argument("--model", default="Camry")
    parser.add_argument("--year-from", type=int, default=2020)
    parser.add_argument("--max-mileage", type=int, default=80000)
    parser.add_argument("--color", default="black")
    parser.add_argument("--limit", type=int, default=4)
    args = parser.parse_args()
    filters = CarSearchFilters(
        brand=args.brand,
        model=args.model,
        year_from=args.year_from,
        max_mileage_km=args.max_mileage,
        color=args.color or None,
        limit=args.limit,
    )
    print(f"Отдельный профиль: {PROFILE_DIR}\nРезультаты: {REPORT_PATH}", flush=True)
    report: dict = {"filters": filters.model_dump(mode="json"), "items": []}
    exit_code = 0
    try:
        cars = asyncio.run(run_probe(filters, pause=None if args.no_pause else wait_for_user))
        report.update(status="ok", items=[car.model_dump(mode="json") for car in cars])
    except ProviderAccessRestricted as error:
        report.update(status="blocked", error=str(error))
        exit_code = 2
    except ProbeWindowClosed as error:
        report.update(status="cancelled", error=str(error))
        exit_code = 130
    except KeyboardInterrupt:
        report.update(status="cancelled")
        exit_code = 130
    except Exception as error:
        report.update(status="error", error=str(error))
        exit_code = 1
    EXPERIMENT_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"Статус: {report['status']}. {report.get('error', '')}", flush=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
