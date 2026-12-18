"""Load public marketplace pages using an isolated Selenium browser."""

import asyncio
import json
import logging
import re
import shutil
from collections.abc import Callable
from urllib.parse import urlsplit

from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.support.ui import WebDriverWait

from app.core.config import get_settings
from app.providers.base import (
    ProviderAccessRestricted,
    ProviderFailure,
    ProviderRequestRejected,
    ProviderUnavailable,
)
from app.providers.browser_diagnostics import screenshot_path
from app.providers.chrome_environment import chrome_environment

log = logging.getLogger(__name__)


class SeleniumPageLoader:
    """Загружает HTML площадки через Selenium и проверяет адрес."""

    def __init__(self, *, host: str, label: str) -> None:
        """Запоминает разрешённый сайт и имя для сообщений."""
        self.host = host
        self.label = label

    def _load(self, url: str, *, validate: Callable[[str], None] | None = None) -> str:
        """Открывает страницу и возвращает её HTML или причину отказа."""
        self._check_url(url)
        options = webdriver.ChromeOptions()
        settings = get_settings()
        if settings.browser_headless:
            options.add_argument("--headless=new")
        binary = settings.browser_executable_path or shutil.which("chromium")
        if binary:
            options.binary_location = binary
        # Let the installed Chrome choose its own current User-Agent and
        # client hints; only the locale is fixed for the Russian marketplace.
        options.add_argument("--lang=ru-RU")
        options.add_experimental_option("prefs", {"intl.accept_languages": "ru-RU,ru,en-US,en"})
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--no-sandbox")
        options.add_argument("--window-size=1920,1080")
        options.set_capability("goog:loggingPrefs", {"performance": "ALL"})
        driver = None
        try:
            driver = webdriver.Chrome(
                options=options,
                service=Service(
                    executable_path=shutil.which("chromedriver"), env=chrome_environment()
                ),
            )
            driver.set_page_load_timeout(25)
            # These are ordinary browser request headers, not an attempt to
            # bypass a security check.  In particular, do not add a fake
            # Referer or cookies: Drom should decide access normally.
            driver.execute_cdp_cmd(
                "Network.setExtraHTTPHeaders",
                {
                    "headers": {
                        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
                        "DNT": "1",
                    }
                },
            )
            driver.get(url)
            self._check_url(driver.current_url)
            if hasattr(driver, "execute_script"):
                WebDriverWait(driver, 10).until(
                    lambda browser: browser.execute_script(
                        "return document.readyState === 'complete' || "
                        "document.readyState === 'interactive';"
                    )
                )
            self._check_response(driver)
            html = driver.page_source
            if len(html.encode("utf-8")) > 3_000_000:
                raise ProviderUnavailable(
                    f"HTML {self.label} превышает допустимый размер",
                    reason=ProviderFailure.SIZE,
                )
            if re.search(
                r"<(?:title|h1)[^>]*>[^<]*(?:captcha|капч|доступ ограничен|"
                r"проверка безопасности)|подтвердите, что вы не робот",
                html,
                re.IGNORECASE,
            ):
                raise ProviderAccessRestricted(
                    f"{self.label} запросил проверку безопасности",
                    reason=ProviderFailure.CHALLENGE,
                )
            if validate is not None:
                validate(html)
            return html
        except WebDriverException as exc:
            if driver is not None:
                self._save_error_screenshot(driver)
            raise ProviderUnavailable(
                f"{self.label}: ошибка Selenium ({type(exc).__name__})",
                reason=ProviderFailure.BROWSER,
            ) from exc
        except Exception:
            if driver is not None:
                self._save_error_screenshot(driver)
            raise
        finally:
            if driver is not None:
                driver.quit()

    def _check_response(self, driver: webdriver.Chrome) -> None:
        """Проверяет статус основного документа среди событий браузера."""
        main_frame = driver.execute_cdp_cmd("Page.getFrameTree", {})["frameTree"]["frame"]["id"]
        status = None
        for entry in driver.get_log("performance"):
            message = json.loads(entry["message"])["message"]
            params = message.get("params", {})
            if (
                message.get("method") == "Network.responseReceived"
                and params.get("type") == "Document"
                and params.get("frameId") == main_frame
            ):
                status = int(params["response"]["status"])
        if status is None:
            raise ProviderUnavailable(
                f"{self.label}: не удалось определить HTTP-статус",
                reason=ProviderFailure.STATUS,
            )
        self.check_http_status(status)

    def check_http_status(self, status: int | None, retry_after: str | None = None) -> None:
        """Различает ограничение доступа, отказ в запросе и недоступность площадки."""
        if status in {401, 403, 429, 439}:
            raise ProviderAccessRestricted(
                f"{self.label} ограничил доступ (HTTP {status})",
                status_code=status,
                reason=ProviderFailure.HTTP,
                retry_after=retry_after,
            )
        if status is not None and 400 <= status < 500:
            raise ProviderRequestRejected(
                f"{self.label} отклонил запрос (HTTP {status})", status_code=status
            )
        if status != 200:
            raise ProviderUnavailable(
                f"{self.label} недоступен (HTTP {status})",
                status_code=status,
                reason=ProviderFailure.HTTP,
            )

    def _save_error_screenshot(self, driver: webdriver.Chrome) -> None:
        """Сохраняет экран при сбое, не подменяя исходное исключение."""
        provider = "drom" if self.host == "auto.drom.ru" else "auto_ru"
        path = screenshot_path(f"{provider}-error")
        if path is None:
            return
        try:
            if driver.save_screenshot(str(path)):
                log.info("Browser error screenshot saved: %s", path.name)
            else:
                log.warning("Browser error screenshot failed")
        except (WebDriverException, OSError) as exc:
            log.warning("Browser error screenshot failed: %s", type(exc).__name__)

    def _check_url(self, url: str) -> None:
        """Не даёт браузеру уйти на чужой сайт."""
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != self.host
            or parsed.port not in (None, 443)
        ):
            raise ProviderUnavailable(f"{self.label}: недопустимый адрес страницы")

    async def load(self, url: str, *, validate: Callable[[str], None] | None = None) -> str:
        """Выполняет загрузку Selenium в отдельном потоке."""
        return await asyncio.to_thread(self._load, url, validate=validate)
