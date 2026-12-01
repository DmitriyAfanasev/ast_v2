"""Visible browser loader for Auto.ru, using a fresh temporary session."""

import logging
import re
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

from app.core.config import get_settings
from app.providers.base import (
    ProviderAccessRestricted,
    ProviderRequestRejected,
    ProviderUnavailable,
)
from app.providers.selenium_pages import SeleniumPageLoader

log = logging.getLogger(__name__)


class VisibleAutoRuLoader:
    def __init__(self, *, pinned_ip: str | None = None) -> None:
        self.pinned_ip = pinned_ip

    async def load(self, url: str) -> str:
        guard = SeleniumPageLoader(host="auto.ru", label="Auto.ru")
        guard._check_url(url)
        settings = get_settings()
        try:
            async with async_playwright() as playwright:
                args = ["--no-sandbox", "--disable-dev-shm-usage"]
                if self.pinned_ip:
                    address = f"[{self.pinned_ip}]" if ":" in self.pinned_ip else self.pinned_ip
                    args += [
                        f"--host-resolver-rules=MAP auto.ru {address}, MAP * ~NOTFOUND",
                        "--no-proxy-server",
                        "--disable-quic",
                        "--disable-webrtc",
                    ]
                browser = await playwright.chromium.launch(
                    executable_path=settings.avito_browser_executable_path or "/usr/bin/chromium",
                    headless=False,
                    args=args,
                )
                try:
                    page = await browser.new_page(locale="ru-RU", service_workers="block")
                    if self.pinned_ip:
                        async def restrict_request(route):
                            parts = urlsplit(route.request.url)
                            try:
                                allowed = (parts.scheme == "https" and parts.hostname == "auto.ru"
                                           and parts.port in (None, 443)
                                           and not parts.username and not parts.password)
                            except ValueError:
                                allowed = False
                            if allowed:
                                await route.continue_()
                            else:
                                await route.abort()

                        await page.route("**/*", restrict_request)
                        await page.route_web_socket("**/*", lambda ws: ws.close())
                    response = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    guard._check_url(page.url)
                    status = response.status if response else None
                    title = await page.title()
                    if status in {401, 403, 429, 439} or re.search(
                        r"captcha|капч|вы не робот|проверка безопасности", title, re.IGNORECASE
                    ):
                        raise ProviderAccessRestricted("Auto.ru запросил проверку доступа")
                    if status is not None and 400 <= status < 500:
                        raise ProviderRequestRejected(
                            f"Auto.ru отклонил запрос (HTTP {status})", status_code=status
                        )
                    if status != 200:
                        raise ProviderUnavailable(f"Auto.ru недоступен (HTTP {status})")
                    # The site loads the catalog characteristics only after opening this panel.
                    if "/cars/new/group/" in page.url or "/cars/used/sale/" in page.url:
                        button = page.get_by_role("button", name="Все характеристики", exact=True)
                        try:
                            await button.first.wait_for(state="visible", timeout=5000)
                            closer = page.get_by_test_id("modalCloser")
                            if await closer.count() and await closer.first.is_visible():
                                await closer.first.click(timeout=2000)
                            await button.first.click(timeout=5000)
                            await page.locator('[class*="ModificationInfo__optionName-"]').first.wait_for(
                                timeout=5000
                            )
                        except PlaywrightError:
                            # The main listing remains useful when the panel is unavailable.
                            log.info("Auto.ru: не удалось открыть полный список характеристик")
                    html = await page.content()
                    if len(html.encode("utf-8")) > 8_000_000:
                        raise ProviderUnavailable("HTML Auto.ru превышает допустимый размер")
                    return html
                finally:
                    await browser.close()
        except PlaywrightError as exc:
            raise ProviderUnavailable(f"Auto.ru: ошибка браузера ({type(exc).__name__})") from exc
