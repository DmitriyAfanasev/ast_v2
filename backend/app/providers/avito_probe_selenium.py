# /// script
# requires-python = ">=3.12"
# dependencies = ["selenium>=4.26,<5"]
# ///
"""Run with: PYTHONPATH=backend uv run backend/app/providers/avito_probe_selenium.py"""

import argparse
import sys
import time
from pathlib import Path

from selenium import webdriver
from selenium.common.exceptions import (
    NoSuchWindowException,
    StaleElementReferenceException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from app.providers.chrome_environment import chrome_environment

HOME_URL = "https://www.avito.ru/"
ERROR_SCREENSHOT = Path(__file__).resolve().parents[3] / "artifacts/avito-selenium/avito_error.png"
CITY_YES = (
    By.XPATH,
    "//*[normalize-space(.)='Это ваш город?']"
    "/ancestor::*[.//*[normalize-space(.)='Изменить']][1]"
    "//*[self::button or @role='button'][normalize-space(.)='Да']",
)
SEARCH_INPUT = (By.CSS_SELECTOR, 'input[data-marker="search-form/suggest/input"]')


def search(driver: webdriver.Chrome, query: str) -> None:
    driver.set_page_load_timeout(30)
    for origin in ("https://avito.ru", "https://www.avito.ru"):
        driver.execute_cdp_cmd(
            "Browser.setPermission",
            {"origin": origin, "permission": {"name": "geolocation"}, "setting": "granted"},
        )
    print("Открываю Авито…", flush=True)
    driver.get(HOME_URL)
    try:
        city_wait = WebDriverWait(driver, 3, ignored_exceptions=(StaleElementReferenceException,))
        city_wait.until(EC.element_to_be_clickable(CITY_YES)).click()
    except TimeoutException:
        pass  # Подсказка о городе необязательна.

    wait = WebDriverWait(driver, 15)
    field = wait.until(EC.element_to_be_clickable(SEARCH_INPUT), "Не найдено поле поиска Авито")
    initial_url = driver.current_url
    field.clear()
    field.send_keys(query, Keys.RETURN)
    wait.until(EC.url_changes(initial_url), "Авито не открыло страницу поиска")
    print(f"Текущая страница: {driver.title}\n{driver.current_url}", flush=True)
    wait.until(
        EC.any_of(
            EC.visibility_of_element_located((By.CSS_SELECTOR, '[data-marker="catalog-serp"]')),
            EC.visibility_of_element_located((By.CSS_SELECTOR, '[data-marker="item"]')),
            EC.text_to_be_present_in_element((By.TAG_NAME, "body"), "Ничего не найдено"),
        ),
        "На странице нет выдачи Авито",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Поиск на Авито в видимом Chrome через Selenium")
    parser.add_argument(
        "--query", default="Audi A8", help="Поисковый запрос (по умолчанию Audi A8)"
    )
    args = parser.parse_args()
    options = webdriver.ChromeOptions()
    options.add_argument("--window-size=1920,1080")
    try:
        with webdriver.Chrome(options=options, service=Service(env=chrome_environment())) as driver:
            try:
                search(driver, args.query)
            except WebDriverException as error:
                print(f"Ошибка поиска: {error.msg}", file=sys.stderr)
                ERROR_SCREENSHOT.parent.mkdir(parents=True, exist_ok=True)
                try:
                    ERROR_SCREENSHOT.write_bytes(driver.get_screenshot_as_png())
                    print(f"Скриншот сохранён: {ERROR_SCREENSHOT}", file=sys.stderr)
                except NoSuchWindowException:
                    print("Окно Chrome уже закрыто, скриншот недоступен.", file=sys.stderr)
                return 1
            print("Поиск выполнен. Оставляю окно открытым на 30 секунд.", flush=True)
            time.sleep(30)
    except (WebDriverException, OSError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
