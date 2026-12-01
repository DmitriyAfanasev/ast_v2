"""Diagnose the same Selenium setup used by the Drom and Auto.ru providers.

Run: PYTHONPATH=backend uv run python -m app.providers.marketplace_probe drom
"""

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.chrome.service import Service

from app.core.config import get_settings
from app.parsers.auto_ru import parse_auto_ru_html
from app.parsers.drom import parse_drom_html
from app.providers.base import ProviderUnavailable
from app.providers.chrome_environment import chrome_environment
from app.providers.selenium_pages import SeleniumPageLoader

SITES = {
    "drom": ("auto.drom.ru", "https://auto.drom.ru/audi/a8/", "Drom"),
    "auto_ru": ("auto.ru", "https://auto.ru/cars/audi/all/", "Auto.ru"),
}


def clean_url(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def run_probe(site: str, url: str | None = None, screenshot: str | None = None) -> int:
    host, default_url, label = SITES[site]
    url = url or default_url
    try:
        SeleniumPageLoader(host=host, label=label)._check_url(url)
    except ProviderUnavailable as exc:
        print(f"Недопустимый адрес: {exc}", file=sys.stderr)
        return 1
    settings = get_settings()
    binary = settings.avito_browser_executable_path or shutil.which("chromium")
    driver_path = shutil.which("chromedriver")
    print(f"Площадка: {label}\nАдрес: {clean_url(url)}", flush=True)
    print(
        f"Headless: {settings.avito_browser_headless}; DISPLAY задан: {bool(os.getenv('DISPLAY'))}"
    )
    exists = bool(binary and Path(binary).is_file())
    print(f"Chrome/Chromium: {binary or 'Selenium Manager'}; существует: {exists}")
    print(f"ChromeDriver: {driver_path or 'Selenium Manager'}", flush=True)
    options = webdriver.ChromeOptions()
    if settings.avito_browser_headless:
        options.add_argument("--headless=new")
    if binary:
        options.binary_location = binary
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--no-sandbox")
    options.add_argument("--window-size=1920,1080")
    options.set_capability("goog:loggingPrefs", {"performance": "ALL"})
    driver = None
    stage = "запуск браузера"
    with tempfile.TemporaryDirectory(prefix="marketplace-probe-") as temp:
        log_path = Path(temp) / "chromedriver.log"
        try:
            print(f"Этап: {stage}", flush=True)
            driver = webdriver.Chrome(
                options=options,
                service=Service(
                    executable_path=driver_path,
                    env=chrome_environment(),
                    service_args=["--verbose"],
                    log_output=str(log_path),
                ),
            )
            print("Браузер запущен", flush=True)
            stage = "открытие страницы"
            print(f"Этап: {stage}", flush=True)
            driver.set_page_load_timeout(25)
            driver.get(url)
            print(f"Итоговый адрес: {clean_url(driver.current_url)}\nЗаголовок: {driver.title}")
            SeleniumPageLoader(host=host, label=label)._check_url(driver.current_url)
            main_frame = driver.execute_cdp_cmd("Page.getFrameTree", {})["frameTree"]["frame"]["id"]
            statuses = []
            for entry in driver.get_log("performance"):
                message = json.loads(entry["message"])["message"]
                params = message.get("params", {})
                if (
                    message.get("method") == "Network.responseReceived"
                    and params.get("type") == "Document"
                    and params.get("frameId") == main_frame
                ):
                    statuses.append(params["response"]["status"])
            print(f"HTTP основного документа: {statuses or 'не определён'}", flush=True)
            if statuses and statuses[-1] >= 400:
                print(f"Площадка вернула HTTP {statuses[-1]}", file=sys.stderr)
                return 2
            html = driver.page_source
            if "captcha" in (driver.title + " " + driver.current_url).casefold() or any(
                text in html.casefold()
                for text in ("подтвердите, что вы не робот", "проверка безопасности")
            ):
                print("Площадка показала проверку доступа / CAPTCHA", file=sys.stderr)
                return 2
            stage = "разбор объявлений"
            print(f"Этап: {stage}", flush=True)
            detail = site == "drom" and urlsplit(driver.current_url).path.endswith(".html")
            listings = (
                parse_drom_html(html, page_url=driver.current_url if detail else None)
                if site == "drom"
                else parse_auto_ru_html(html)
            )
            print(f"Объявлений разобрано: {len(listings)}", flush=True)
            for car in listings[:3]:
                address = clean_url(car.source_url or "")
                print(f"{car.brand} {car.model} · {car.year or 'год не указан'} · {address}")
            return 0
        except (WebDriverException, OSError, ValueError, KeyError, ProviderUnavailable) as exc:
            message = getattr(exc, "msg", str(exc)).splitlines()[0]
            print(
                f"Ошибка на этапе «{stage}»: {type(exc).__name__}: {message}",
                file=sys.stderr,
            )
            if log_path.exists():
                for line in log_path.read_text(errors="replace").splitlines():
                    if "No usable sandbox" in line:
                        print(
                            "Chrome: недоступна песочница браузера в этом окружении",
                            file=sys.stderr,
                        )
                        break
            return 1
        finally:
            if driver is not None:
                if screenshot:
                    try:
                        driver.save_screenshot(screenshot)
                        print(f"Скриншот: {screenshot}")
                    except WebDriverException:
                        print("Не удалось сохранить скриншот", file=sys.stderr)
                driver.quit()


def main() -> int:
    parser = argparse.ArgumentParser(description="Проба Selenium для Drom или Auto.ru")
    parser.add_argument("site", choices=sorted(SITES))
    parser.add_argument("--url", help="HTTPS-адрес страницы выбранной площадки")
    parser.add_argument("--screenshot", help="Сохранить скриншот открытой страницы")
    args = parser.parse_args()
    return run_probe(args.site, args.url, args.screenshot)


if __name__ == "__main__":
    raise SystemExit(main())
