"""Загрузка карточек Авито в сохраняемом профиле Scrapling."""

import asyncio
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from urllib.parse import urlsplit

from patchright.sync_api import BrowserContext, Page, Route
from patchright.sync_api import Error as BrowserError
from scrapling import Selector
from scrapling.engines.toolbelt.custom import Response
from scrapling.fetchers import StealthySession

from app.core.config import Settings
from app.domain.errors import InvalidListing
from app.domain.schemas import CarListing
from app.domain.urls import validate_public_url
from app.parsers.avito import MAX_PHOTOS, parse_avito_listing, validate_listing_url
from app.providers.avito_check import ACCESS_CHECK, AvitoCheck
from app.providers.base import (
    ProviderAccessRestricted,
    ProviderRequestRejected,
    ProviderUnavailable,
)
from app.providers.browser_profile import lock_browser_profile

log = logging.getLogger(__name__)
_CARD_MARKERS = 'link[rel="canonical"], [data-marker="item-view/title-info"]'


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
    *,
    after_check: bool = False,
    allow_history: bool = False,
) -> None:
    """Отличает ограничение доступа и удалённую карточку от временной ошибки.

    После автоматического прохождения проверки исходный статус и история переходов
    могут относиться к странице проверки, поэтому решение принимается по наличию
    карточки в содержимом. Для повторно используемой вкладки история также
    накапливается между объявлениями.
    """
    heading = " ".join(page.css("title::text, h1::text").getall())
    restricted = ACCESS_CHECK.search(heading)
    if restricted or (not after_check and page.status in {401, 403, 429, 439}):
        log.warning(
            "Авито ограничило загрузку объявления",
            extra={"event_fields": {"platform": "avito", "http_status": page.status}},
        )
        raise AvitoAccessRestricted(page.status)
    if page.status >= 500 or page.status == 408:
        raise ProviderUnavailable("Авито временно недоступно")
    if after_check and page.status != 200 and not page.css(_CARD_MARKERS):
        log.warning(
            "Проверка Авито не открыла карточку объявления",
            extra={"event_fields": {"platform": "avito", "http_status": page.status}},
        )
        raise AvitoAccessRestricted(page.status)
    if (
        (not after_check and page.status != 200)
        or re.search(r"объявление (?:удалено|закрыто|не найдено|снято)", heading, re.I)
        or page.css('[data-marker="item-view/closed"], [data-marker="item-view/removed"]')
    ):
        raise ProviderRequestRejected("Объявление Авито недоступно", status_code=page.status)
    if validate_listing_url(page.url) != url or (
        not (after_check or allow_history) and page.history
    ):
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
    """Открывает объявления Авито в тёплой сессии с общим профилем браузера."""

    def __init__(
        self,
        settings: Settings,
    ) -> None:
        """Принимает настройки профиля, прокси и времени жизни тёплой сессии."""
        self._settings = settings
        self._check = AvitoCheck()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="avito-browser")
        self._session: StealthySession | None = None
        self._context: BrowserContext | None = None
        self._route_target = ""
        self._last_used = 0.0
        self._idle_timer: threading.Timer | None = None
        self._idle_generation = 0
        self._closed = False

    def _open_session(
        self,
        *,
        headless: bool,
        interactive: bool,
    ) -> tuple[StealthySession, BrowserContext]:
        """Открывает браузер с общим профилем и необязательным прокси."""
        settings = self._settings
        proxy = None
        if settings.avito_proxy_server:
            proxy = {"server": settings.avito_proxy_server}
            if settings.avito_proxy_username:
                proxy.update(
                    username=settings.avito_proxy_username,
                    password=settings.avito_proxy_password.get_secret_value(),
                )
        session = StealthySession(
            real_chrome=True,
            headless=headless,
            extra_flags=["--ozone-platform=wayland"]
            if interactive and settings.avito_wayland
            else [],
            user_data_dir=str(settings.avito_browser_profile_path.expanduser()),
            proxy=proxy,
            locale="ru-RU",
            timezone_id="Europe/Moscow",
            timeout=45_000,
            retries=1,
            google_search=False,
            additional_args={
                "service_workers": "block",
                "ignore_https_errors": False,
                "accept_downloads": False,
                "permissions": [],
            },
        )
        session.start()
        context = session.context
        if context is None:
            session.close()
            raise ProviderUnavailable("Не удалось открыть профиль Авито")
        return session, context

    @contextmanager
    def _temporary_session(
        self,
        *,
        headless: bool,
        interactive: bool,
    ) -> Iterator[tuple[StealthySession, BrowserContext]]:
        """Открывает разовую сессию и закрывает её при выходе."""
        session, context = self._open_session(headless=headless, interactive=interactive)
        try:
            yield session, context
        finally:
            try:
                session.close()
            except Exception:
                log.warning("Не удалось закрыть браузер Авито", exc_info=True)

    def _ensure_session(
        self,
        *,
        headless: bool,
    ) -> tuple[StealthySession, BrowserContext]:
        """Возвращает тёплую сессию или открывает новую в потоке браузера."""
        self._cancel_idle_timer()
        session, context = self._session, self._context
        if session is None or context is None:
            session, context = self._open_session(headless=headless, interactive=False)
            self._session, self._context = session, context
            self._route_target = ""
            if headless:
                context.route("**/*", lambda route: _route_request(route, self._route_target))
        self._last_used = time.monotonic()
        return session, context

    def _close_session(self) -> None:
        """Закрывает тёплый браузер и сохраняет изменения профиля."""
        self._cancel_idle_timer()
        session = self._session
        self._session = None
        self._context = None
        self._route_target = ""
        if session is None:
            return
        try:
            session.close()
        except Exception:
            log.warning("Не удалось закрыть браузер Авито", exc_info=True)

    def _cancel_idle_timer(self) -> None:
        """Отменяет запланированное закрытие тёплой сессии."""
        timer = self._idle_timer
        self._idle_timer = None
        if timer is not None:
            timer.cancel()

    def _touch_session(self) -> None:
        """Продлевает жизнь тёплой сессии после обращения к браузеру."""
        self._last_used = time.monotonic()
        self._schedule_idle_close()

    def _schedule_idle_close(
        self,
        delay: float | None = None,
    ) -> None:
        """Планирует закрытие тёплой сессии после простоя."""
        self._cancel_idle_timer()
        if self._session is None:
            return
        wait = self._settings.avito_session_idle_seconds if delay is None else delay
        if wait <= 0:
            self._close_session()
            return
        self._idle_generation += 1
        timer = threading.Timer(
            wait,
            self._request_idle_close,
            args=(self._idle_generation,),
        )
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _request_idle_close(
        self,
        generation: int,
    ) -> None:
        """Передаёт проверку простоя в поток браузера."""
        try:
            self._executor.submit(self._close_if_idle, generation)
        except RuntimeError:
            return

    def _close_if_idle(
        self,
        generation: int,
    ) -> None:
        """Закрывает браузер, если с последнего запроса прошло достаточно времени."""
        if generation != self._idle_generation:
            return
        self._idle_timer = None
        if self._session is None:
            return
        remaining = self._settings.avito_session_idle_seconds - (
            time.monotonic() - self._last_used
        )
        if remaining > 0:
            self._schedule_idle_close(remaining)
            return
        log.info("Закрываю сессию Авито после простоя")
        self._close_session()

    def _fetch(
        self,
        url: str,
        manual_check: Callable[[Page], None] | None,
    ) -> CarListing:
        """Выполняет синхронные операции Scrapling в выделенном потоке браузера."""
        settings = self._settings
        gallery_urls: list[str] = []
        collect = partial(_collect_gallery, url=url, urls=gallery_urls)
        if manual_check is not None:
            self._close_session()
            try:
                with self._temporary_session(
                    headless=False,
                    interactive=True,
                ) as (_session, context):
                    tab = context.new_page()
                    tab.goto(url, wait_until="commit", timeout=45_000)
                    manual_check(tab)
                    if validate_listing_url(tab.url) != url:
                        raise InvalidListing("Открыта другая карточка Авито")
                    return parse_avito_listing(Selector(tab.content(), url=url), page_url=url)
            except (BrowserError, OSError, RuntimeError) as exc:
                raise ProviderUnavailable("Не удалось загрузить страницу Авито") from exc
        try:
            session, _context = self._ensure_session(headless=settings.browser_headless)
            self._route_target = url
            page = session.fetch(url, page_action=collect)
        except (BrowserError, OSError, RuntimeError) as exc:
            self._close_session()
            raise ProviderUnavailable("Не удалось загрузить страницу Авито") from exc
        try:
            try:
                _check_page(page, url, allow_history=True)
            except AvitoAccessRestricted as restriction:
                page = self._retry_after_restriction(url, gallery_urls, restriction)
            return parse_avito_listing(page, page_url=url, gallery_urls=gallery_urls)
        finally:
            self._touch_session()

    def _retry_after_restriction(
        self,
        url: str,
        gallery_urls: list[str],
        restriction: AvitoAccessRestricted,
    ) -> Response:
        """Пробует пройти проверку в видимом браузере и сохранить cookies профиля."""

        def solve_and_collect(
            page: Page,
        ) -> None:
            """Проходит проверку, возвращается к карточке и собирает кадры."""
            if self._check(page) and page.url != url:
                page.goto(url, wait_until="commit", timeout=45_000)
            _collect_gallery(page, url=url, urls=gallery_urls)

        log.warning(
            "Повторяю загрузку Авито в видимом браузере для прохождения проверки",
            extra={
                "event_fields": {
                    "platform": "avito",
                    "http_status": restriction.status_code,
                }
            },
        )
        self._close_session()
        try:
            session, _context = self._ensure_session(headless=False)
            page = session.fetch(url, page_action=solve_and_collect)
        except (BrowserError, OSError, RuntimeError) as exc:
            self._close_session()
            log.warning(
                "Не удалось открыть видимый браузер для проверки Авито",
                extra={"event_fields": {"platform": "avito"}},
                exc_info=True,
            )
            raise restriction from exc
        _check_page(page, url, after_check=True)
        log.info(
            "Профиль Авито сохранён после проверки доступа",
            extra={"event_fields": {"platform": "avito", "http_status": page.status}},
        )
        return page

    async def get_listing_by_url(
        self,
        url: str,
        *,
        manual_check: Callable[[Page], None] | None = None,
    ) -> CarListing:
        """Удерживает блокировку профиля до окончания загрузки, в том числе при отмене."""
        canonical = validate_listing_url(url)
        profile_path = str(self._settings.avito_browser_profile_path.expanduser())
        async with lock_browser_profile(profile_path):
            task = asyncio.wrap_future(
                self._executor.submit(self._fetch, canonical, manual_check)
            )
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                await asyncio.gather(task, return_exceptions=True)
                raise

    async def aclose(self) -> None:
        """Закрывает тёплый браузер и останавливает выделенный поток."""
        if self._closed:
            return
        self._closed = True
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(self._executor, self._close_session)
        finally:
            await loop.run_in_executor(None, self._executor.shutdown, True)
