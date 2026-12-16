"""Загрузка карточек Авито в сохраняемом профиле Scrapling."""

import asyncio
import logging
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, closing
from contextvars import copy_context
from functools import partial
from urllib.parse import urlsplit

from patchright.sync_api import BrowserContext, Page, Route
from patchright.sync_api import Error as BrowserError
from patchright.sync_api import TimeoutError as BrowserTimeout
from scrapling import Selector
from scrapling.engines.toolbelt.custom import Response
from scrapling.fetchers import StealthySession

from app.core.config import Settings
from app.domain.errors import InvalidListing
from app.domain.schemas import CarListing
from app.domain.urls import validate_public_url
from app.parsers.avito import MAX_PHOTOS, VIDEO_SELECTOR, parse_avito_listing, validate_listing_url
from app.providers.avito_check import ACCESS_CHECK, AvitoCheck
from app.providers.avito_check.results import (
    CheckProgress,
    CheckResult,
    CheckStatistics,
    ManualCheckTimeout,
    wait_for_manual_check,
)
from app.providers.avito_options import collect_equipment_options
from app.providers.base import (
    ProviderAccessRestricted,
    ProviderRequestRejected,
    ProviderUnavailable,
)
from app.providers.browser_diagnostics import screenshot_path
from app.providers.browser_profile import lock_browser_profile

log = logging.getLogger(__name__)
CARD_MARKERS = 'link[rel="canonical"], [data-marker="item-view/title-info"]'


class AvitoAccessRestricted(ProviderAccessRestricted):
    """Различает ограничение запросов и проверку браузера по ответу Авито."""

    def __init__(self, status_code: int) -> None:
        """Сохраняет только HTTP-статус без содержимого страницы."""
        self.status_code = status_code
        super().__init__(f"Авито ограничило доступ (HTTP {status_code})")


def validate_listing_response(page: Response, url: str, *, after_check: bool = False) -> None:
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
    if after_check and page.status != 200 and not page.css(CARD_MARKERS):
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
    if validate_listing_url(page.url) != url:
        raise InvalidListing("Авито перенаправило запрос на другую страницу")


def route_listing_request(route: Route, url: str) -> None:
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


def collect_gallery_photos(
    page: Page,
    *,
    url: str,
    urls: list[str],
    video_urls: list[str] | None = None,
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
    posters: set[str] = set()
    last_slide: str | None = None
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
            frames = slides.evaluate_all(
                """(images, videoSelector) => {
                    const selected = document.querySelector(
                        '[data-marker="item-view/main-gallery"] [role="option"][aria-selected="true"]'
                    );
                    const videoSelected = selected && (selected.matches(videoSelector) ||
                        selected.querySelector(videoSelector));
                    const current = images.length === 3 ? 1 : images.length === 1 ? 0 : -1;
                    return images.map((image, index) => {
                        const parent = image.parentElement;
                        const video = (videoSelected && index === current) ||
                            image.closest(videoSelector) ||
                            (parent.querySelectorAll('img').length === 1 &&
                                parent.querySelector(videoSelector));
                        return video ? {poster: image.src} : image.src;
                    });
                }""",
                VIDEO_SELECTOR,
            )
            # Не сдвигаем позиции соседей, даже если на месте одного из них видео.
            sources: list[str | None] = []
            for frame in frames:
                if isinstance(frame, dict):
                    posters.add(frame["poster"])
                    sources.append(None)
                else:
                    sources.append(frame)
            if index == 0 and len(sources) == 3:
                last_slide, *sources = sources
            for source in sources:
                if isinstance(source, str) and source not in urls:
                    urls.append(source)
            if len(urls) >= MAX_PHOTOS:
                break
    except BrowserError:
        log.warning("Не удалось пролистать всю галерею Авито, собрано кадров: %s", len(urls))
    if last_slide and last_slide not in urls and len(urls) < MAX_PHOTOS:
        urls.append(last_slide)
    if posters:
        urls[:] = [source for source in urls if source not in posters]
        if video_urls is not None:
            video_urls.extend(sorted(posters))


def collect_listing_details(
    page: Page,
    *,
    url: str,
    gallery_urls: list[str],
    equipment_options: list[str],
    video_urls: list[str] | None = None,
) -> None:
    """Собирает фотографии и опции до закрытия вкладки."""
    collect_gallery_photos(page, url=url, urls=gallery_urls, video_urls=video_urls)
    equipment_options.extend(collect_equipment_options(page, url))


class AvitoBrowser:
    """Загружает карточки и управляет синхронной сессией в одном потоке Scrapling."""

    def __init__(self, settings: Settings) -> None:
        """Запоминает параметры запуска браузера и проверки доступа."""
        self.settings = settings
        self.check_access = AvitoCheck(attempts=settings.avito_check_attempts)
        self.check_statistics = CheckStatistics()
        self.session: StealthySession | None = None
        self.headless = settings.browser_headless
        self.route_target = ""

    def open_session(
        self,
        *,
        headless: bool,
        interactive: bool = False,
    ) -> tuple[StealthySession, BrowserContext]:
        """Открывает браузер с общим профилем и необязательным прокси."""
        settings = self.settings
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
            raise BrowserError("Не удалось открыть профиль Авито")
        log.info(
            "Открыт профиль Авито",
            extra={"event_fields": {"platform": "avito", "headless": headless}},
        )
        return session, context

    def get_or_open_session(self, *, require_visible: bool = False) -> StealthySession:
        """Переиспользует сессию, кроме перехода из фонового режима в видимый."""
        if self.session is not None:
            if not require_visible or not self.headless:
                return self.session
            self.close_session()

        self.headless = self.settings.browser_headless and not require_visible
        self.session, context = self.open_session(
            headless=self.headless,
            interactive=not self.headless and self.settings.avito_manual_check_timeout_seconds > 0,
        )
        if self.headless:
            context.route("**/*", lambda route: route_listing_request(route, self.route_target))
        return self.session

    def close_session(self) -> None:
        """Закрывает Chromium и даёт ему записать профиль на диск."""
        session = self.session
        self.session = None
        if session is None:
            return
        try:
            session.close()
        except (BrowserError, OSError, RuntimeError):
            log.warning(
                "Не удалось закрыть браузер Авито, сохранение профиля не подтверждено",
                exc_info=True,
            )
        else:
            log.info("Браузер Авито штатно закрыт")

    def fetch_with_manual_check(self, url: str, manual_check: Callable[[Page], None]) -> CarListing:
        """Открывает разовое окно и подтверждает доступ только к исходной карточке."""
        self.close_session()
        try:
            with self.check_statistics.track("manual"):
                session, context = self.open_session(headless=False, interactive=True)
                with closing(session):
                    tab = context.new_page()
                    tab.goto(url, wait_until="commit", timeout=45_000)
                    manual_check(tab)
                    if validate_listing_url(tab.url) != url:
                        raise InvalidListing("Открыта другая карточка Авито")
                    equipment_options = collect_equipment_options(tab, url)
                    return parse_avito_listing(
                        Selector(tab.content(), url=url),
                        page_url=url,
                        equipment_options=equipment_options,
                    )
        except (BrowserError, OSError, RuntimeError) as exc:
            raise ProviderUnavailable("Не удалось загрузить страницу Авито") from exc

    def fetch_listing(self, url: str) -> CarListing:
        """Загружает карточку и при ограничении один раз открывает её для проверки."""
        gallery_urls: list[str] = []
        video_urls: list[str] = []
        equipment_options: list[str] = []
        collect = partial(
            collect_listing_details,
            url=url,
            gallery_urls=gallery_urls,
            equipment_options=equipment_options,
            video_urls=video_urls,
        )
        try:
            self.route_target = url
            session = self.get_or_open_session()
            page = session.fetch(url, page_action=collect)
        except (BrowserError, OSError, RuntimeError) as exc:
            self.close_session()
            timed_out = isinstance(exc, BrowserTimeout | TimeoutError)
            log.warning(
                "Не удалось загрузить страницу Авито",
                extra={
                    "event_fields": {
                        "platform": "avito",
                        "event": "avito_load_failed",
                        "reason": "timeout" if timed_out else "load_error",
                    },
                },
            )
            raise ProviderUnavailable("Не удалось загрузить страницу Авито") from exc
        try:
            validate_listing_response(page, url)
        except AvitoAccessRestricted as restriction:
            return self.retry_in_visible_browser(url, gallery_urls, restriction)
        return parse_avito_listing(
            page,
            page_url=url,
            gallery_urls=gallery_urls,
            equipment_options=equipment_options,
            video_urls=video_urls,
        )

    def verify_open_page(
        self,
        page: Page,
        *,
        url: str,
        gallery_urls: list[str],
        equipment_options: list[str],
        video_urls: list[str],
        progress: CheckProgress,
    ) -> None:
        """При отказе передаёт ту же вкладку пользователю, если ожидание включено."""
        progress.browser_page = page
        try:
            result = self.check_access.check_page(page)
            progress.failure = result
            if result == CheckResult.SUCCESS:
                if page.url != url:
                    page.goto(url, wait_until="commit", timeout=45_000)
                page.locator('[data-marker="item-view/title-info"]').first.wait_for(
                    state="visible",
                    timeout=self.check_access.verification_result_timeout_ms,
                )
            else:
                progress.failure = result
                timeout = self.settings.avito_manual_check_timeout_seconds
                if timeout:
                    self.check_statistics.record("automatic", result)
                    progress.mode = "manual"
                    progress.failure = CheckResult.REJECTED
                    wait_for_manual_check(page, timeout_seconds=timeout)
            collect_listing_details(
                page,
                url=url,
                gallery_urls=gallery_urls,
                equipment_options=equipment_options,
                video_urls=video_urls,
            )
        except (BrowserError, OSError, RuntimeError, InvalidListing) as exc:
            # Scrapling перехватывает исключения page_action и всё равно возвращает ответ.
            progress.action_error = exc

    def _save_error_screenshot(self, page: Page) -> None:
        """Сохраняет вкладку при сбое загрузки карточки Авито."""
        try:
            path = screenshot_path("avito-error")
            if path is None:
                return
            page.screenshot(path=str(path), timeout=5000, full_page=True)
            log.info("Скриншот ошибки Авито сохранён: %s", path.name)
        except Exception as exc:
            log.warning("Не удалось сохранить скриншот ошибки Авито: %s", type(exc).__name__)

    def retry_in_visible_browser(
        self,
        url: str,
        gallery_urls: list[str],
        restriction: AvitoAccessRestricted,
    ) -> CarListing:
        """Подтверждает доступ после проверки URL и разбора карточки в видимом браузере."""
        log.info(
            "Повторяю загрузку Авито в видимом браузере для прохождения проверки",
            extra={"event_fields": {"platform": "avito", "http_status": restriction.status_code}},
        )
        equipment_options: list[str] = []
        try:
            with self.check_statistics.track("automatic") as progress:
                session = self.get_or_open_session(require_visible=True)
                video_urls: list[str] = []
                action = partial(
                    self.verify_open_page,
                    url=url,
                    gallery_urls=gallery_urls,
                    equipment_options=equipment_options,
                    video_urls=video_urls,
                    progress=progress,
                )
                page = session.fetch(url, page_action=action)
                if progress.action_error is not None:
                    raise progress.action_error
                validate_listing_response(page, url, after_check=True)
                return parse_avito_listing(
                    page,
                    page_url=url,
                    gallery_urls=gallery_urls,
                    equipment_options=equipment_options,
                    video_urls=video_urls,
                )
        except ManualCheckTimeout as exc:
            if progress.browser_page is not None and progress.failure is CheckResult.SUCCESS:
                self._save_error_screenshot(progress.browser_page)
            self.close_session()
            raise restriction from exc
        except (InvalidListing, ProviderUnavailable):
            if progress.browser_page is not None and progress.failure is CheckResult.SUCCESS:
                self._save_error_screenshot(progress.browser_page)
            self.close_session()
            raise
        except (BrowserError, OSError, RuntimeError) as exc:
            if progress.browser_page is not None and progress.failure is CheckResult.SUCCESS:
                self._save_error_screenshot(progress.browser_page)
            self.close_session()
            raise restriction from exc


class AvitoProvider:
    """Последовательно обрабатывает заявки, занимая профиль на весь срок жизни браузера."""

    def __init__(self, settings: Settings) -> None:
        """Создаёт выделенный поток. Браузер запускается при первой заявке."""
        self.browser = AvitoBrowser(settings)
        self.profile_path = str(settings.avito_browser_profile_path.expanduser())
        self.idle_seconds = settings.avito_session_idle_seconds
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="avito-browser")
        self.request_lock = asyncio.Lock()
        self.profile = AsyncExitStack()
        self.idle_task: asyncio.Task[None] | None = None
        self.closed = False

    async def run_in_browser_thread[T](self, operation: Callable[[], T]) -> T:
        """Передаёт контекст заявки в поток и при отмене дожидается завершения операции."""
        loop = asyncio.get_running_loop()
        task = loop.run_in_executor(self.executor, copy_context().run, operation)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    def cancel_idle_close(self) -> None:
        """Отменяет ожидание простоя под блокировкой заявок."""
        if self.idle_task is not None:
            self.idle_task.cancel()
            self.idle_task = None

    async def close_after_idle(self) -> None:
        """Освобождает профиль, если за время ожидания не поступила новая заявка."""
        await asyncio.sleep(self.idle_seconds)
        async with self.request_lock:
            self.idle_task = None
            log.info("Закрываю сессию Авито после простоя")
            await self.release_profile()

    async def release_profile(self) -> None:
        """Снимает межпроцессную блокировку только после завершения работы Chromium."""
        try:
            if self.browser.session is not None:
                await self.run_in_browser_thread(self.browser.close_session)
        finally:
            await self.profile.aclose()

    async def get_listing_by_url(
        self,
        url: str,
        *,
        manual_check: Callable[[Page], None] | None = None,
    ) -> CarListing:
        """Переиспользует открытый профиль. После ручной проверки сразу освобождает его."""
        canonical = validate_listing_url(url)
        async with self.request_lock:
            if self.closed:
                raise ProviderUnavailable("Провайдер Авито уже закрыт")
            self.cancel_idle_close()
            if self.browser.session is None:
                await self.profile.enter_async_context(lock_browser_profile(self.profile_path))
            try:
                if manual_check is not None:
                    return await self.run_in_browser_thread(
                        partial(self.browser.fetch_with_manual_check, canonical, manual_check),
                    )
                return await self.run_in_browser_thread(
                    partial(self.browser.fetch_listing, canonical),
                )
            finally:
                if self.browser.session is None or self.idle_seconds == 0:
                    await self.release_profile()
                else:
                    self.idle_task = asyncio.create_task(self.close_after_idle())

    async def aclose(self) -> None:
        """Дожидается текущей заявки, закрывает браузер и останавливает поток один раз."""
        async with self.request_lock:
            if self.closed:
                return
            self.closed = True
            self.cancel_idle_close()
            try:
                await self.release_profile()
            finally:
                await asyncio.to_thread(self.executor.shutdown)
