"""Selenium-based Avito browser implementation."""

import asyncio
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from selenium import webdriver
from selenium.common.exceptions import (
    StaleElementReferenceException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from app.core.config import get_settings
from app.domain.schemas import CarSearchFilters
from app.parsers.avito import AvitoDocument, validate_listing_url
from app.providers.base import ProviderUnavailable
from app.providers.chrome_environment import chrome_environment


@asynccontextmanager
async def chrome_context() -> AsyncIterator[webdriver.Chrome]:
    """Create a Chrome WebDriver instance."""
    options = webdriver.ChromeOptions()
    settings = get_settings()
    if settings.avito_browser_headless:
        options.add_argument("--headless=new")
    binary = settings.avito_browser_executable_path or shutil.which("chromium")
    if binary:
        options.binary_location = binary
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--no-sandbox")
    options.add_argument("--window-size=1920,1080")
    driver_path = shutil.which("chromedriver")
    service = Service(executable_path=driver_path, env=chrome_environment())
    driver = webdriver.Chrome(options=options, service=service)
    try:
        yield driver
    finally:
        driver.quit()


HOME_URL = "https://www.avito.ru/"
CITY_YES = (
    By.XPATH,
    "//*[normalize-space(.)='Это ваш город?']"
    "/ancestor::*[.//*[normalize-space(.)='Изменить']][1]"
    "//*[self::button or @role='button'][normalize-space(.)='Да']",
)
COOKIE_ACCEPT = (
    By.CSS_SELECTOR,
    'button[data-marker="cookie-banner/accept"]',
)
SEARCH_INPUT = (By.CSS_SELECTOR, 'input[data-marker="search-form/suggest/input"]')


def _perform_search(driver: webdriver.Chrome, query: str) -> None:
    """Synchronous search logic (runs in thread)."""
    driver.set_page_load_timeout(30)
    for origin in ("https://avito.ru", "https://www.avito.ru"):
        driver.execute_cdp_cmd(
            "Browser.setPermission",
            {"origin": origin, "permission": {"name": "geolocation"}, "setting": "granted"},
        )
    print("Открываю Авито…", flush=True)
    driver.get(HOME_URL)
    try:
        wait = WebDriverWait(driver, 5, ignored_exceptions=(StaleElementReferenceException,))
        try:
            wait.until(EC.element_to_be_clickable(COOKIE_ACCEPT)).click()
        except TimeoutException:
            pass  # Куки могут быть уже приняты или баннера нет.
        try:
            wait.until(EC.element_to_be_clickable(CITY_YES)).click()
        except TimeoutException:
            pass  # Подсказка о городе необязательна.
    except Exception:
        pass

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


async def run_search(driver: webdriver.Chrome, query: str) -> None:
    """Run search in a thread pool."""
    await asyncio.to_thread(_perform_search, driver, query)


class SeleniumAvitoBrowser:
    """Selenium-based implementation of AvitoBrowser protocol."""

    async def search(self, filters: CarSearchFilters) -> list[AvitoDocument]:
        """Search Avito and return list of parsed listings."""
        try:
            async with asyncio.timeout(90):
                async with chrome_context() as driver:
                    await run_search(driver, self._build_query(filters))
                    # Extract listing URLs from search results
                    urls = driver.execute_script("""
                        var links = [...document.querySelectorAll('h2 a[href]'),
                            ...document.querySelectorAll('.item h3 a')]
                            .filter(a => a.href.includes('/avtomobili/'))
                            .map(a => a.href);
                        return links;
                    """)
                    documents: list[AvitoDocument] = []
                    for url in urls[: filters.limit]:
                        try:
                            validated = validate_listing_url(url)
                            async with chrome_context() as dl_driver:
                                dl_driver.get(validated)
                                WebDriverWait(dl_driver, 15).until(
                                    EC.presence_of_element_located((By.TAG_NAME, "body"))
                                )
                                title = dl_driver.title
                                text = dl_driver.find_element(By.TAG_NAME, "body").text
                                doc = AvitoDocument(
                                    url=dl_driver.current_url,
                                    title=title,
                                    text=text,
                                    photos=(),
                                )
                                documents.append(doc)
                        except Exception:
                            continue
                    return documents
        except WebDriverException as error:
            raise ProviderUnavailable(
                f"Selenium search failed: {error}"
            ) from error

    def _build_query(self, filters: CarSearchFilters) -> str:
        parts = [filters.brand or "", filters.model or ""]
        return " ".join(p for p in parts if p)

    async def get_listing(self, url: str) -> AvitoDocument:
        """Get a single listing by URL."""
        async with asyncio.timeout(45):
            async with chrome_context() as driver:
                driver.get(url)
                WebDriverWait(driver, 15).until(
                    EC.presence_of_element_located((By.TAG_NAME, "body"))
                )
                title = driver.title
                text = driver.find_element(By.TAG_NAME, "body").text
                return AvitoDocument(
                    url=driver.current_url,
                    title=title,
                    text=text,
                    photos=(),
                )
