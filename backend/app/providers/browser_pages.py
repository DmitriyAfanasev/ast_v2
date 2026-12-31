"""Изолированная загрузка HTML площадок и проверка ответов браузера."""

import logging
import re
import shutil
from collections.abc import Callable
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, async_playwright

from app.core.config import get_settings
from app.providers.base import (
    ProviderAccessRestricted,
    ProviderFailure,
    ProviderRequestRejected,
    ProviderUnavailable,
)
from app.providers.browser_diagnostics import screenshot_path
from app.providers.chrome_environment import chrome_environment, marketplace_browser_args

log = logging.getLogger(__name__)


class BrowserPageLoader:
    """Загружает HTML площадки через Playwright и проверяет адрес.

    :ivar host: Имя узла сервиса.
    :ivar label: Подпись для отображения.
    """

    def __init__(self, *, host: str, label: str) -> None:
        """Запоминает разрешённый сайт и имя для сообщений.

        :param host: Имя узла сервиса.
        :param label: Подпись для отображения.
        """
        self.host = host
        self.label = label

    async def load(self, url: str, *, validate: Callable[[str], None] | None = None) -> str:
        """Загружает HTML в отдельном браузере и проверяет его до закрытия страницы.

        :param url: Адрес ресурса.
        :param validate: Проверка загруженных данных.
        :returns: Содержимое страницы.
        :raises ProviderUnavailable: Площадка не вернула пригодный ответ.
        """
        self.check_url(url)
        settings = get_settings()
        try:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(
                    executable_path=settings.browser_executable_path or shutil.which("chromium"),
                    headless=settings.browser_headless,
                    args=marketplace_browser_args(settings.browser_disk_cache_mib),
                    env={**chrome_environment()},
                )
                try:
                    page = await browser.new_page(
                        locale="ru-RU",
                        viewport={"width": 1920, "height": 1080},
                        extra_http_headers={
                            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
                            "DNT": "1",
                        },
                    )
                    return await self._read_page(page, url, validate)
                finally:
                    await browser.close()
        except PlaywrightError as exc:
            raise ProviderUnavailable(
                f"{self.label}: ошибка браузера ({type(exc).__name__})",
                reason=ProviderFailure.BROWSER,
            ) from exc

    async def _read_page(
        self,
        page: Page,
        url: str,
        validate: Callable[[str], None] | None,
    ) -> str:
        """Проверяет конечный адрес, статус документа и разметку, сохраняя снимок при сбое.

        :param page: Страница площадки.
        :param url: Адрес ресурса.
        :param validate: Проверка загруженных данных.
        :returns: Текст страницы.
        :raises ProviderUnavailable: Площадка не вернула пригодный ответ.
        :raises ProviderAccessRestricted: Площадка ограничила доступ.
        """
        try:
            response = await page.goto(url, timeout=25_000)
            self.check_url(page.url)
            if response is None:
                raise ProviderUnavailable(
                    f"{self.label}: не удалось определить HTTP-статус",
                    reason=ProviderFailure.STATUS,
                )
            self.check_http_status(response.status)
            html = await page.content()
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
        except Exception:
            await self._save_error_screenshot(page)
            raise

    def check_http_status(self, status: int | None) -> None:
        """Различает ограничение доступа, отказ в запросе и недоступность площадки.

        :param status: Код HTTP или None при отсутствии ответа.
        :raises ProviderAccessRestricted: Площадка ограничила доступ.
        :raises ProviderRequestRejected: Площадка отклонила запрос.
        :raises ProviderUnavailable: Площадка не вернула пригодный ответ.
        """
        if status in {401, 403, 429, 439}:
            raise ProviderAccessRestricted(
                f"{self.label} ограничил доступ (HTTP {status})",
                status_code=status,
                reason=ProviderFailure.HTTP,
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

    async def _save_error_screenshot(self, page: Page) -> None:
        """Сохраняет экран при сбое, не подменяя исходное исключение.

        :param page: Страница площадки.
        """
        provider = "drom" if self.host == "auto.drom.ru" else "auto_ru"
        path = screenshot_path(f"{provider}-error")
        if path is None:
            return
        try:
            await page.screenshot(path=str(path), timeout=5000)
            log.info("Browser error screenshot saved: %s", path.name)
        except (PlaywrightError, OSError) as exc:
            log.warning("Browser error screenshot failed: %s", type(exc).__name__)

    def check_url(self, url: str) -> None:
        """Не даёт браузеру уйти на чужой сайт.

        :param url: Адрес ресурса.
        :raises ProviderUnavailable: Площадка не вернула пригодный ответ.
        """
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != self.host
            or parsed.port not in (None, 443)
        ):
            raise ProviderUnavailable(f"{self.label}: недопустимый адрес страницы")
