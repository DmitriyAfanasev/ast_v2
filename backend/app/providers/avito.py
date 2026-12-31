"""Загрузка карточек Авито в сохраняемом профиле Scrapling."""

import asyncio
import logging
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, ExitStack, closing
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
from app.domain.errors import InvalidListing, ListingExcluded
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.urls import validate_public_url
from app.parsers.avito import (
    GENERATION_INPUT,
    MAX_PHOTOS,
    VIDEO_SELECTOR,
    AvitoSearchPage,
    build_search_url,
    is_search_destination,
    parse_avito_listing,
    parse_avito_search,
    validate_listing_url,
)
from app.providers.avito_check import ACCESS_CHECK, RESTRICTED_STATUSES, AvitoCheck
from app.providers.avito_check.results import (
    CheckProgress,
    CheckResult,
    CheckStatistics,
)
from app.providers.avito_filters import AppliedFilters, apply_avito_filters
from app.providers.avito_options import collect_equipment_options
from app.providers.base import (
    ProviderAccessRestricted,
    ProviderFailure,
    ProviderRequestRejected,
    ProviderUnavailable,
)
from app.providers.browser_diagnostics import log_search_request, screenshot_path
from app.providers.browser_profile import lock_browser_profile, profile_slot
from app.providers.chrome_environment import disk_cache_flag
from app.providers.request_spacing import wait_for_marketplace

log = logging.getLogger(__name__)
CARD_MARKERS = 'link[rel="canonical"], [data-marker="item-view/title-info"]'
PUZZLE_LOADERS = frozenset(
    {"gcaptcha4.geetest.com", "gcaptcha4.geevisit.com", "gcaptcha4.gsensebot.com"},
)
PUZZLE_STATIC_HOSTS = frozenset({"static.geetest.com", "static.geevisit.com"})
AVITO_CHECK_PATHS = frozenset(
    {"/web/5/firewallCaptcha/get", "/web/3/firewallPow/get", "/web/3/firewallPow/verify"},
)


class AvitoAccessRestricted(ProviderAccessRestricted):
    """Различает ограничение запросов и проверку браузера по ответу Авито."""

    def __init__(self, status_code: int) -> None:
        """Сохраняет только HTTP-статус без содержимого страницы.

        :param status_code: Код ответа HTTP.
        """
        super().__init__(f"Авито ограничило доступ (HTTP {status_code})", status_code=status_code)


def validate_listing_response(page: Response, url: str, *, after_check: bool = False) -> None:
    """Отличает ограничение доступа и удалённую карточку от временной ошибки.

    После автоматического прохождения проверки исходный статус и история переходов
    могут относиться к странице проверки, поэтому решение принимается по наличию
    карточки в содержимом. Для повторно используемой вкладки история также
    накапливается между объявлениями.

    :param page: Страница площадки.
    :param url: Адрес ресурса.
    :param after_check: Действие после проверки.
    :raises AvitoAccessRestricted: Авито ограничил доступ.
    :raises ProviderUnavailable: Авито временно недоступно.
    :raises ListingExcluded: Объявление закрыто на Авито.
    :raises ProviderRequestRejected: Объявление Авито недоступно.
    :raises InvalidListing: Авито перенаправило запрос на другую страницу.
    """
    heading = " ".join(page.css("title::text, h1::text").getall())
    restricted = ACCESS_CHECK.search(heading)
    if restricted or (not after_check and page.status in RESTRICTED_STATUSES):
        log.warning(
            "Авито ограничило загрузку объявления",
            extra={"event_fields": {"platform": "avito", "http_status": page.status}},
        )
        raise AvitoAccessRestricted(page.status)
    if page.status >= 500 or page.status == 408:
        raise ProviderUnavailable("Авито временно недоступно")
    if (
        re.search(r"объявление (?:удалено|закрыто|снято)", heading, re.I)
        or page.css('[data-marker="item-view/closed"], [data-marker="item-view/removed"]')
        or (
            "объявление не посмотреть" in heading.casefold()
            and page.xpath('//text()[normalize-space(.)="Объявление закрыто."]')
        )
    ):
        raise ListingExcluded("Объявление закрыто на Авито.")
    if after_check and page.status != 200 and not page.css(CARD_MARKERS):
        log.warning(
            "Проверка Авито не открыла карточку объявления",
            extra={"event_fields": {"platform": "avito", "http_status": page.status}},
        )
        raise AvitoAccessRestricted(page.status)
    if (not after_check and page.status != 200) or re.search(
        r"объявление не найдено", heading, re.I,
    ):
        raise ProviderRequestRejected("Объявление Авито недоступно", status_code=page.status)
    if validate_listing_url(page.url) != url:
        raise InvalidListing("Авито перенаправило запрос на другую страницу")


def _allows_puzzle_resource(
    method: str,
    resource_type: str,
    host: str,
    path: str,
) -> bool:
    """Разрешает только инициализацию проверки Авито и загрузку ресурсов пазла.

    :param method: Метод запроса.
    :param resource_type: Тип запрашиваемого ресурса.
    :param host: Имя узла сервиса.
    :param path: Путь к ресурсу.
    :returns: True, если ресурс допустим для проверки.
    """
    if method == "POST":
        return (
            host == "www.avito.ru"
            and path in AVITO_CHECK_PATHS
            and resource_type in {"fetch", "xhr"}
        )
    if method != "GET":
        return False
    if host in PUZZLE_LOADERS:
        return resource_type == "script" and path == "/load"
    return host in PUZZLE_STATIC_HOSTS and resource_type in {"script", "stylesheet", "image"}


def route_listing_request(route: Route, url: str) -> None:
    """Разрешает исходную карточку или выдачу, ресурсы Авито и загрузку пазла.

    :param route: Маршрут запроса.
    :param url: Адрес ресурса.
    """
    request = route.request
    try:
        target = validate_public_url(request.url)
    except InvalidListing:
        route.abort()
        return
    parts = urlsplit(target)
    host = parts.hostname or ""
    if _allows_puzzle_resource(request.method, request.resource_type, host, parts.path):
        route.continue_()
    elif request.method == "GET" and (
        (
            request.resource_type == "document"
            and (target == url or is_search_destination(url, target, navigation=True))
        )
        or (
            request.resource_type in {"script", "stylesheet", "xhr", "fetch", "image"}
            and (host == "www.avito.ru" or host.endswith(".avito.st"))
        )
    ):
        route.continue_()
    else:
        route.abort()


def _wait_for_generation_filter(tab: Page, url: str) -> None:
    """Дожидается выбранного поколения, если Авито перенесло его из адреса в форму.

    :param tab: Вкладка браузера.
    :param url: Адрес ресурса.
    """
    target = tab.url
    if is_search_destination(url, target):
        return
    if not is_search_destination(url, target, navigation=True):
        return
    tab.locator(f'{GENERATION_INPUT}[value]:not([value=""])').first.wait_for(
        state="attached",
        timeout=10_000,
    )


def collect_gallery_photos(
    page: Page,
    *,
    url: str,
    urls: list[str],
    video_urls: list[str] | None = None,
) -> None:
    """Собирает крупные кадры при переключении слайдов до закрытия вкладки Scrapling.

    :param page: Страница площадки.
    :param url: Адрес ресурса.
    :param urls: Адреса ресурсов в порядке обхода.
    :param video_urls: Ссылки на видеозаписи.
    """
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
    """Собирает фотографии и опции до закрытия вкладки.

    :param page: Страница площадки.
    :param url: Адрес ресурса.
    :param gallery_urls: Ссылки на фотографии галереи.
    :param equipment_options: Опции комплектации.
    :param video_urls: Ссылки на видеозаписи.
    """
    collect_gallery_photos(page, url=url, urls=gallery_urls, video_urls=video_urls)
    equipment_options.extend(collect_equipment_options(page, url))


class AvitoBrowser:
    """Загружает карточки и управляет синхронной сессией в одном потоке Scrapling.

    :ivar settings: Настройки текущего процесса.
    :ivar check_access: Проверять ли доступ.
    :ivar check_statistics: Статистика проверок.
    :ivar session: Сессия для выполнения операции.
    :ivar headless: Запуск без окна.
    :ivar route_target: Целевой адрес маршрута.
    """

    def __init__(self, settings: Settings) -> None:
        """Запоминает параметры запуска браузера и проверки доступа.

        :param settings: Настройки приложения.
        """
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
        """Открывает профиль Авито. При ручной проверке Chrome загружает GeeTest напрямую.

        :param headless: Запуск без окна.
        :param interactive: Допускается ли взаимодействие с пользователем.
        :returns: Сессия и контекст браузера.
        :raises BrowserError: Не удалось открыть профиль Авито.
        """
        settings = self.settings
        proxy = None
        context_options: dict[str, str | bool | list[str] | dict[str, str]] = {
            "service_workers": "block",
            "ignore_https_errors": False,
            "accept_downloads": False,
            "permissions": [],
        }
        if settings.avito_proxy_server:
            proxy = {"server": settings.avito_proxy_server}
            if settings.avito_proxy_username:
                proxy.update(
                    username=settings.avito_proxy_username,
                    password=settings.avito_proxy_password.get_secret_value(),
                )
            if interactive:
                # Scrapling удаляет bypass из обычного proxy при валидации.
                context_options["proxy"] = {
                    **proxy,
                    "bypass": ",".join(sorted(PUZZLE_LOADERS | PUZZLE_STATIC_HOSTS)),
                }
        flags = [disk_cache_flag(settings.browser_disk_cache_mib)]
        if interactive and settings.avito_wayland:
            flags.append("--ozone-platform=wayland")
        session = StealthySession(
            real_chrome=True,
            headless=headless,
            block_webrtc=True,
            extra_flags=flags,
            user_data_dir=str(settings.avito_browser_profile_path.expanduser()),
            proxy=proxy,
            locale="ru-RU",
            timezone_id="Europe/Moscow",
            timeout=45_000,
            retries=1,
            google_search=False,
            additional_args=context_options,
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
        """Переиспользует сессию, кроме перехода из фонового режима в видимый.

        :param require_visible: Требовать ли видимости элемента.
        :returns: Действующая сессия браузера.
        """
        if self.session is not None:
            if not require_visible or not self.headless:
                return self.session
            self.close_session()

        self.headless = self.settings.browser_headless and not require_visible
        self.session, context = self.open_session(headless=self.headless)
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
        """Открывает разовое окно и подтверждает доступ только к исходной карточке.

        :param url: Адрес ресурса.
        :param manual_check: Ручная проверка в браузере.
        :returns: Карточка автомобиля с данными источника.
        :raises InvalidListing: Открыта другая карточка Авито.
        :raises ProviderUnavailable: Не удалось загрузить страницу Авито.
        """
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

    def fetch_search(self, url: str, filters: CarSearchFilters | None = None) -> AvitoSearchPage:
        """Загружает выдачу по построенному адресу и различает отказ и пустой результат.

        :param url: Адрес ресурса.
        :param filters: Условия подбора автомобиля.
        :returns: Страница выдачи Авито.
        :raises ProviderUnavailable: Не удалось загрузить выдачу Авито.
        :raises AvitoAccessRestricted: Авито ограничил доступ.
        """
        self.route_target = url
        log_search_request("avito", url)
        result: CheckResult | None = None
        applied: AppliedFilters | None = None
        action_error: BrowserError | OSError | RuntimeError | None = None

        def filter_results(tab: Page) -> None:
            """Дожидается исходного поколения и применяет условия текущей попытки.

            :param tab: Вкладка браузера.
            """
            nonlocal applied
            _wait_for_generation_filter(tab, url)
            if filters is not None:
                applied = apply_avito_filters(tab, url, filters)

        def verify_search(tab: Page) -> None:
            """Сохраняет результат проверки, поскольку Scrapling перехватывает ошибки действия.

            :param tab: Вкладка браузера.
            """
            nonlocal result, action_error
            try:
                if not self.check_access.is_search_restricted(tab):
                    filter_results(tab)
                    return
                check = checks.enter_context(self.check_statistics.track("automatic"))
                if self.check_access.is_check_required(tab):
                    log.info(
                        "Прохожу проверку Авито на выдаче в текущем сеансе",
                        extra={"event_fields": {"platform": "avito"}},
                    )
                    check.failure = self.check_access.check_page(tab)
                    if check.failure is not CheckResult.SUCCESS:
                        result = check.failure
                        return
                    tab.goto(url, wait_until="commit", timeout=45_000)
                result = self.check_access.check_page(tab, search=True)
                check.failure = result
                if result is CheckResult.SUCCESS:
                    filter_results(tab)
            except (BrowserError, OSError, RuntimeError) as exc:
                action_error = exc

        with ExitStack() as checks:
            try:
                session = self.get_or_open_session()
                page = session.fetch(url, page_action=verify_search)
                if action_error is not None:
                    raise action_error
            except ProviderUnavailable:
                raise
            except (BrowserError, OSError, RuntimeError) as exc:
                self.close_session()
                raise ProviderUnavailable(
                    "Не удалось загрузить выдачу Авито",
                    reason=ProviderFailure.BROWSER,
                ) from exc
            if result is not None and result is not CheckResult.SUCCESS:
                raise AvitoAccessRestricted(page.status)
            return self._parse_search_response(page, url, applied)

    def _parse_search_response(
        self,
        page: Response,
        url: str,
        applied: AppliedFilters | None = None,
    ) -> AvitoSearchPage:
        """Принимает только итоговую выдачу исходного запроса, включая подтверждённую пустую.

        :param page: Страница площадки.
        :param url: Адрес ресурса.
        :param applied: Применённые условия.
        :returns: Страница выдачи Авито.
        :raises AvitoAccessRestricted: Авито ограничил доступ.
        :raises ProviderUnavailable: Площадка не вернула пригодный ответ.
        :raises ProviderRequestRejected: Площадка отклонила запрос.
        """
        heading = " ".join(page.css("title::text, h1::text").getall())
        if page.status in RESTRICTED_STATUSES or ACCESS_CHECK.search(heading):
            log.warning(
                "Авито ограничило доступ к поиску",
                extra={"event_fields": {"platform": "avito", "http_status": page.status}},
            )
            raise AvitoAccessRestricted(page.status)
        if page.status >= 500 or page.status == 408 or page.url.startswith("chrome-error:"):
            raise ProviderUnavailable("Авито временно недоступно")
        if page.status != 200:
            raise ProviderRequestRejected("Авито отклонило запрос", status_code=page.status)
        if applied and page.url != applied.url:
            raise ProviderRequestRejected("Авито изменило выдачу после выбора фильтров")
        if not is_search_destination(url, page.url, page=page, filtered=applied is not None):
            raise ProviderRequestRejected("Авито перенаправило поиск на другую страницу")
        try:
            results = parse_avito_search(page)
        except InvalidListing as exc:
            raise ProviderUnavailable(
                "Не удалось разобрать выдачу Авито",
                reason=ProviderFailure.LOAD,
            ) from exc
        if applied and applied.dates:
            for listing in results.listings:
                if listing.published_at is None:
                    listing.published_at = applied.dates.get(listing.external_id)
        return results

    def fetch_listing(self, url: str) -> CarListing:
        """Загружает карточку и при ограничении один раз открывает её для проверки.

        :param url: Адрес ресурса.
        :returns: Карточка автомобиля с данными источника.
        :raises ProviderUnavailable: Не удалось загрузить страницу Авито.
        """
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
        """Собирает данные исходной карточки только при подтверждённом доступе.

        :param page: Страница площадки.
        :param url: Адрес ресурса.
        :param gallery_urls: Ссылки на фотографии галереи.
        :param equipment_options: Опции комплектации.
        :param video_urls: Ссылки на видеозаписи.
        :param progress: Состояние выполнения.
        """
        progress.browser_page = page
        try:
            result = self.check_access.check_page(page)
            progress.failure = result
            if result != CheckResult.SUCCESS:
                return
            if page.url != url:
                page.goto(url, wait_until="commit", timeout=45_000)
            page.locator('[data-marker="item-view/title-info"]').first.wait_for(
                state="visible",
                timeout=self.check_access.verification_result_timeout_ms,
            )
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
        """Сохраняет вкладку при сбое загрузки карточки Авито.

        :param page: Страница площадки.
        """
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
        """Подтверждает доступ после проверки URL и разбора карточки в видимом браузере.

        :param url: Адрес ресурса.
        :param gallery_urls: Ссылки на фотографии галереи.
        :param restriction: Ограничение площадки.
        :returns: Карточка автомобиля с данными источника.
        """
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
                if progress.browser_page is not None and progress.failure != CheckResult.SUCCESS:
                    raise restriction
                validate_listing_response(page, url, after_check=True)
                return parse_avito_listing(
                    page,
                    page_url=url,
                    gallery_urls=gallery_urls,
                    equipment_options=equipment_options,
                    video_urls=video_urls,
                )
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
    """Последовательно обрабатывает заявки, занимая профиль на весь срок жизни браузера.

    :ivar browser: Браузер текущего процесса.
    :ivar listing_timeout: Тайм-аут загрузки объявления.
    :ivar _finishing: Признак завершения работы.
    :ivar profile_path: Путь к профилю браузера.
    :ivar idle_seconds: Допустимый простой в секундах.
    :ivar max_pages: Предельное число страниц.
    :ivar pages_loaded: Число загруженных страниц.
    :ivar executor: Исполнитель операций браузера.
    :ivar request_lock: Блокировка на время запроса.
    :ivar profile: Профиль для операции.
    :ivar idle_task: Задача отслеживания простоя.
    :ivar closed: Завершена ли работа с ресурсом.
    """

    def __init__(self, settings: Settings, *, listing_timeout: float | None = None) -> None:
        """Задаёт срок автоматического чтения карточки в секундах вместе с ожиданием профиля.

        :param settings: Настройки приложения.
        :param listing_timeout: Тайм-аут загрузки объявления.
        """
        self.browser = AvitoBrowser(settings)
        self.listing_timeout = listing_timeout
        self._finishing: set[asyncio.Task[CarListing]] = set()
        self.profile_path = str(settings.avito_browser_profile_path.expanduser())
        self.idle_seconds = settings.avito_session_idle_seconds
        self.max_pages = settings.browser_session_max_pages
        self.pages_loaded = 0
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="avito-browser")
        self.request_lock = asyncio.Lock()
        self.profile = AsyncExitStack()
        self.idle_task: asyncio.Task[None] | None = None
        self.closed = False

    async def run_in_browser_thread[T](self, operation: Callable[[], T]) -> T:
        """Передаёт контекст заявки в поток и при отмене дожидается завершения операции.

        :param operation: Выполняемая операция.
        :returns: Результат переданной операции.
        """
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
            self.pages_loaded = 0
            await self.profile.aclose()

    async def get_listing_by_url(
        self,
        url: str,
        *,
        manual_check: Callable[[Page], None] | None = None,
    ) -> CarListing:
        """Переиспользует открытый профиль. После ручной проверки сразу освобождает его.

        :param url: Адрес ресурса.
        :param manual_check: Ручная проверка в браузере.
        :returns: Карточка автомобиля с данными источника.
        """
        canonical = validate_listing_url(url)
        if manual_check is not None:
            return await self._execute(
                partial(self.browser.fetch_with_manual_check, canonical, manual_check),
            )
        operation = partial(self.browser.fetch_listing, canonical)
        if self.listing_timeout is None:
            return await self._execute(operation)
        return await self._read_with_deadline(operation, self.listing_timeout)

    async def _read_with_deadline(
        self,
        operation: Callable[[], CarListing],
        seconds: float,
    ) -> CarListing:
        """Ограничивает ожидание, оставляя блокировку профиля у работающего потока Chromium.

        :param operation: Выполняемая операция.
        :param seconds: Длительность в секундах.
        :returns: Карточка автомобиля с данными источника.
        :raises ProviderUnavailable: Истёк срок чтения карточки Авито.
        """
        task = asyncio.create_task(self._execute(operation))
        try:
            async with asyncio.timeout(seconds):
                return await asyncio.shield(task)
        except TimeoutError as error:
            log.warning("Истёк срок чтения карточки Авито: %s с", seconds)
            raise ProviderUnavailable(
                "Истёк срок чтения карточки Авито",
                reason=ProviderFailure.BROWSER,
            ) from error
        finally:
            if not task.done():
                # Отменяем и ожидание в очереди. Активный поток закончит работу под тем же
                # замком, а его поздний результат уже не попадёт в подбор.
                self._finishing.add(task)
                task.add_done_callback(self._finish_read)
                task.cancel()

    def _finish_read(self, task: asyncio.Task[CarListing]) -> None:
        """Освобождает ссылку на отменённое чтение и фиксирует сбой при завершении.

        :param task: Асинхронная задача под наблюдением.
        """
        self._finishing.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            log.error("Ошибка завершения чтения карточки Авито", exc_info=error)

    async def search_page(
        self,
        filters: CarSearchFilters,
        slug: str | None,
        page: int,
    ) -> AvitoSearchPage:
        """Строит адрес выдачи из фильтров и открывает его в том же профиле, что и карточки.

        :param filters: Условия поиска автомобиля.
        :param slug: Сегмент пути площадки.
        :param page: Номер страницы.
        :returns: Страница выдачи Авито.
        """
        url = build_search_url(filters, city_slug=slug, page=page, prefer_catalog=True)
        return await self._execute(partial(self.browser.fetch_search, url, filters))

    async def _execute[T](self, operation: Callable[[], T]) -> T:
        """Последовательно выполняет операции в профиле и продлевает его срок простоя.

        :param operation: Выполняемая операция.
        :returns: Результат переданной операции.
        :raises ProviderUnavailable: Провайдер Авито уже закрыт.
        """
        async with profile_slot(self.request_lock):
            if self.closed:
                raise ProviderUnavailable("Провайдер Авито уже закрыт")
            self.cancel_idle_close()
            if self.browser.session is None:
                await self.profile.enter_async_context(lock_browser_profile(self.profile_path))
            try:
                await wait_for_marketplace("avito", self.browser.settings)
                return await self.run_in_browser_thread(operation)
            finally:
                self.pages_loaded += 1
                if (
                    self.browser.session is None
                    or self.idle_seconds == 0
                    or self.pages_loaded >= self.max_pages
                ):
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
