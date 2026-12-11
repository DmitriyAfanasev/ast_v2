"""Загрузка карточек Авито в сохраняемом профиле Scrapling."""

import asyncio
import logging
import re
from collections.abc import Callable
from functools import partial
from urllib.parse import urlsplit

from patchright.sync_api import Error as BrowserError
from patchright.sync_api import Page, Route
from scrapling import Selector
from scrapling.engines.toolbelt.custom import Response
from scrapling.fetchers import StealthySession

from app.core.config import Settings
from app.domain.errors import InvalidListing
from app.domain.schemas import CarListing
from app.domain.urls import validate_public_url
from app.parsers.avito import MAX_PHOTOS, parse_avito_listing, validate_listing_url
from app.providers.base import (
    ProviderAccessRestricted,
    ProviderRequestRejected,
    ProviderUnavailable,
)
from app.providers.browser_profile import lock_browser_profile

log = logging.getLogger(__name__)
_ACCESS_CHECK = re.compile(
    r"captcha|капч|доступ ограничен|проблем\w* с\s*ip|проверка безопасности"
    r"|подтвердите,? что вы не робот|слишком много запросов|проверяем браузер|проверка браузера",
    re.I,
)


class AvitoAccessRestricted(ProviderAccessRestricted):
    """Различает ограничение запросов и проверку браузера по ответу Авито."""

    def __init__(
        self,
        status_code: int,
    ) -> None:
        """Сохраняет только HTTP-статус без содержимого страницы."""
        self.status_code = status_code
        super().__init__(f"Авито ограничило доступ (HTTP {status_code})")


def _check_page(
    page: Response,
    url: str,
) -> None:
    """Отличает ограничение доступа и удалённую карточку от временной ошибки."""
    heading = " ".join(page.css("title::text, h1::text").getall())
    if page.status in {401, 403, 429, 439} or _ACCESS_CHECK.search(heading):
        log.warning(
            "Авито ограничило загрузку объявления",
            extra={"event_fields": {"platform": "avito", "http_status": page.status}},
        )
        raise AvitoAccessRestricted(page.status)
    if page.status >= 500 or page.status == 408:
        raise ProviderUnavailable("Авито временно недоступно")
    if (
        page.status != 200
        or re.search(r"объявление (?:удалено|закрыто|не найдено|снято)", heading, re.I)
        or page.css('[data-marker="item-view/closed"], [data-marker="item-view/removed"]')
    ):
        raise ProviderRequestRejected("Объявление Авито недоступно", status_code=page.status)
    if validate_listing_url(page.url) != url or page.history:
        raise InvalidListing("Авито перенаправило запрос на другую страницу")


def _route_request(
    route: Route,
    url: str,
) -> None:
    """Разрешает только исходную карточку и ресурсы Авито, исключая сторонние страницы."""
    request = route.request
    try:
        target = validate_public_url(request.url)
    except InvalidListing:
        route.abort()
        return
    host = urlsplit(target).hostname or ""
    if request.method == "GET" and (
        (request.resource_type == "document" and target == url)
        or (
            request.resource_type in {"script", "stylesheet", "xhr", "fetch"}
            and (host == "www.avito.ru" or host.endswith(".avito.st"))
        )
    ):
        route.continue_()
    else:
        route.abort()


def _collect_gallery(
    page: Page,
    *,
    url: str,
    urls: list[str],
) -> None:
    """Собирает крупные кадры при переключении слайдов до закрытия вкладки Scrapling."""
    page.wait_for_timeout(1500)
    if page.url != url:
        return
    gallery = page.locator('[data-marker="item-view/main-gallery"]').first
    slides = gallery.locator("#gallery-slider img[src]")
    options = gallery.locator('[role="listbox"] [role="option"]')
    if not slides.count():
        return
    try:
        for index in range(min(options.count(), MAX_PHOTOS)):
            option = options.nth(index)
            if option.get_attribute("aria-selected", timeout=800) != "true":
                option.locator("button").first.dispatch_event("click", timeout=800)
                option.locator('xpath=self::*[@aria-selected="true"]').wait_for(
                    state="attached",
                    timeout=800,
                )
            # В DOM остаются текущий кадр и два соседних, включая последний перед первым.
            sources = slides.evaluate_all(
                "images => images.map(image => image.src)",
            )
            for source in sources:
                if isinstance(source, str) and source not in urls:
                    urls.append(source)
            if len(urls) >= MAX_PHOTOS:
                break
    except BrowserError:
        log.warning("Не удалось пролистать всю галерею Авито, собрано кадров: %s", len(urls))


class AvitoProvider:
    """Открывает одно объявление через отдельный профиль браузера Авито."""

    def __init__(
        self,
        settings: Settings,
    ) -> None:
        """Принимает настройки профиля и необязательного прокси."""
        self._settings = settings

    def _fetch(
        self,
        url: str,
        manual_check: Callable[[Page], None] | None,
    ) -> CarListing:
        """Выполняет синхронные операции Scrapling в одном потоке и закрывает браузер."""
        settings = self._settings
        gallery_urls: list[str] = []
        proxy = None
        if settings.avito_proxy_server:
            proxy = {"server": settings.avito_proxy_server}
            if settings.avito_proxy_username:
                proxy.update(
                    username=settings.avito_proxy_username,
                    password=settings.avito_proxy_password.get_secret_value(),
                )
        try:
            with StealthySession(
                real_chrome=True,
                headless=settings.browser_headless if manual_check is None else False,
                extra_flags=["--ozone-platform=wayland"]
                if manual_check and settings.avito_wayland
                else [],
                user_data_dir=str(settings.avito_browser_profile_path.expanduser()),
                proxy=proxy,
                locale="ru-RU",
                timezone_id="Europe/Moscow",
                timeout=45_000,
                retries=1,
                google_search=False,
                page_action=partial(_collect_gallery, url=url, urls=gallery_urls),
                additional_args={
                    "service_workers": "block",
                    "ignore_https_errors": False,
                    "accept_downloads": False,
                    "permissions": [],
                },
            ) as session:
                if session.context is None:
                    raise ProviderUnavailable("Не удалось открыть профиль Авито")
                if manual_check is not None:
                    tab = session.context.new_page()
                    tab.goto(url, wait_until="commit", timeout=45_000)
                    manual_check(tab)
                    if validate_listing_url(tab.url) != url:
                        raise InvalidListing("Открыта другая карточка Авито")
                    return parse_avito_listing(Selector(tab.content(), url=url), page_url=url)
                session.context.route("**/*", lambda route: _route_request(route, url))
                page = session.fetch(url)
        except (BrowserError, OSError, RuntimeError) as exc:
            raise ProviderUnavailable("Не удалось загрузить страницу Авито") from exc
        _check_page(page, url)
        return parse_avito_listing(page, page_url=url, gallery_urls=gallery_urls)

    async def get_listing_by_url(
        self,
        url: str,
        *,
        manual_check: Callable[[Page], None] | None = None,
    ) -> CarListing:
        """Удерживает блокировку профиля до закрытия браузера, в том числе при отмене."""
        canonical = validate_listing_url(url)
        profile_path = str(self._settings.avito_browser_profile_path.expanduser())
        async with lock_browser_profile(profile_path):
            task = asyncio.create_task(asyncio.to_thread(self._fetch, canonical, manual_check))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                await asyncio.gather(task, return_exceptions=True)
                raise
