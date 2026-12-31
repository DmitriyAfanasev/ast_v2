"""Загрузчик Auto.ru через видимый браузер с новой временной сессией."""

import asyncio
import ipaddress
import json
import logging
import re
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from playwright.async_api import (
    BrowserContext,
    BrowserType,
    Page,
    ProxySettings,
    Response,
    Route,
    ViewportSize,
    async_playwright,
)
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from pydantic import JsonValue

from app.core.config import get_settings
from app.providers.base import (
    ProviderAccessRestricted,
    ProviderFailure,
    ProviderUnavailable,
)
from app.providers.browser_diagnostics import screenshot_path
from app.providers.browser_pages import BrowserPageLoader
from app.providers.browser_profile import lock_browser_profile
from app.providers.chrome_environment import marketplace_browser_args
from app.providers.request_spacing import wait_for_marketplace

log = logging.getLogger(__name__)
_STARTUP_TIMEOUT_MS = 10_000
_VIEWPORT: ViewportSize = {"width": 1920, "height": 1080}


class BrowserStartupError(ProviderUnavailable):
    """Сообщает о сбое до начала обращения к Auto.ru."""


async def resolve_static_host() -> str:
    """Возвращает проверенный публичный IP сервера скриптов Auto.ru.

    :returns: Проверенный адрес узла.
    :raises ProviderUnavailable: Площадка не вернула пригодный ответ.
    """
    try:
        records = await asyncio.get_running_loop().getaddrinfo(
            "st.avto.ru",
            443,
            type=socket.SOCK_STREAM,
        )
        addresses = [ipaddress.ip_address(record[4][0]) for record in records]
    except (OSError, ValueError) as exc:
        raise ProviderUnavailable(
            "Auto.ru: не удалось определить адрес статических ресурсов"
        ) from exc
    if not addresses or any(not address.is_global or address.is_multicast for address in addresses):
        raise ProviderUnavailable("Auto.ru: недопустимый адрес статических ресурсов")
    return str(addresses[0])


def allowed_pinned_request(url: str, method: str, resource_type: str) -> bool:
    """Разрешает запросы к площадке и загрузку её публичных скриптов и стилей.

    :param url: Адрес ресурса.
    :param method: Метод запроса.
    :param resource_type: Тип запрашиваемого ресурса.
    :returns: True, если запрос к закреплённому адресу разрешён.
    """
    parts = urlsplit(url)
    try:
        return (
            parts.scheme == "https"
            and parts.port in (None, 443)
            and not parts.username
            and not parts.password
            and (
                parts.hostname == "auto.ru"
                or (
                    parts.hostname == "st.avto.ru"
                    and method == "GET"
                    and resource_type in {"script", "stylesheet"}
                )
            )
        )
    except ValueError:
        return False


@asynccontextmanager
async def auto_ru_browser_context(
    chromium: BrowserType,
    *,
    executable_path: str,
    args: list[str],
    proxy: ProxySettings | None,
    profile_path: str,
) -> AsyncIterator[BrowserContext]:
    """Открывает временный контекст или заблокированный сохраняемый профиль Auto.ru.

    :param chromium: Экземпляр Chromium.
    :param executable_path: Путь к исполняемому файлу.
    :param args: Позиционные аргументы вызова.
    :param proxy: Настройки прокси.
    :param profile_path: Путь к профилю браузера.
    :yields: Контекст браузера на время операции.
    :raises BrowserStartupError: Не удалось запустить браузер.
    """
    if profile_path:
        async with lock_browser_profile(profile_path):
            try:
                context = await chromium.launch_persistent_context(
                    user_data_dir=profile_path,
                    executable_path=executable_path,
                    headless=False,
                    args=args,
                    proxy=proxy,
                    locale="ru-RU",
                    timezone_id="Europe/Moscow",
                    viewport=_VIEWPORT,
                    service_workers="block",
                    timeout=_STARTUP_TIMEOUT_MS,
                )
            except PlaywrightTimeoutError as exc:
                raise BrowserStartupError(
                    f"Chromium не запустился за {_STARTUP_TIMEOUT_MS // 1000} с, "
                    "проверьте блокировку профиля Auto.ru",
                    reason=ProviderFailure.BROWSER,
                ) from exc
            except PlaywrightError as exc:
                raise BrowserStartupError(
                    "Не удалось запустить Chromium с профилем Auto.ru",
                    reason=ProviderFailure.BROWSER,
                ) from exc
            try:
                yield context
            finally:
                await context.close()
    else:
        browser = await chromium.launch(
            executable_path=executable_path,
            headless=False,
            args=args,
            proxy=proxy,
        )
        try:
            context = await browser.new_context(
                locale="ru-RU",
                timezone_id="Europe/Moscow",
                viewport=_VIEWPORT,
                service_workers="block",
            )
            yield context
        finally:
            await browser.close()


def is_access_challenge(title: str, url: str) -> bool:
    """Определяет страницу проверки доступа Auto.ru по заголовку или адресу.

    :param title: Заголовок для отображения.
    :param url: Адрес ресурса.
    :returns: True, если получена страница проверки.
    """
    path = urlsplit(url).path.casefold()
    return bool(
        re.search(
            r"captcha|капч|вы не робот|проверка безопасности|верификаци[яи]", title, re.IGNORECASE
        )
        or "showcaptcha" in path
    )


@dataclass(frozen=True)
class AutoRuPage:
    """Содержит HTML страницы и собранные данные каталога Auto.ru.

    :ivar html: Исходная разметка страницы.
    :ivar catalog_specs: Характеристики каталога.
    :ivar catalog_equipment: Оснащение по каталогу.
    """

    html: str
    catalog_specs: dict[str, str]
    catalog_equipment: list[str] = field(default_factory=list)


def parse_catalog_specs(payload: JsonValue) -> dict[str, str]:
    """Извлекает характеристики каталога, не относящиеся к конкретному автомобилю.

    :param payload: Разобранный ответ каталога Авто.ру.
    :returns: Характеристики с единицами измерения по названиям.
    """
    if not isinstance(payload, dict) or not isinstance(data := payload.get("data"), dict):
        return {}
    groups = data.get("tech_info_group")
    if not isinstance(groups, list) or len(groups) > 100:
        return {}
    result: dict[str, str] = {}
    for group in groups:
        if not isinstance(group, dict) or not isinstance(entities := group.get("entity"), list):
            continue
        for item in entities[:100]:
            if not isinstance(item, dict):
                continue
            name, value, units = item.get("name"), item.get("value"), item.get("units", "")
            if (
                not isinstance(name, str)
                or not isinstance(value, str)
                or not isinstance(units, str)
            ):
                continue
            name = " ".join(name.split())[:150]
            value = " ".join(f"{value} {units}".split())[:500]
            if name and value:
                result.setdefault(name, value)
    return result


def matches_catalog_request(
    url: str,
    method: str,
    status: int,
    body: str | None,
    tech_id: str,
) -> bool:
    """Проверяет, относится ли ответ к каталогу нужной модификации.

    :param url: Адрес ресурса.
    :param method: Метод запроса.
    :param status: Код ответа HTTP.
    :param body: Тело запроса к каталогу.
    :param tech_id: Технический идентификатор.
    :returns: True, если вариант соответствует запросу каталога.
    """
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.hostname != "auto.ru"
        or parts.path != "/-/ajax/desktop-search/getCatalogTechInfo/"
        or method != "POST"
        or status != 200
    ):
        return False
    try:
        value = json.loads(body or "{}")
    except (ValueError, TypeError):
        return False
    return isinstance(value, dict) and str(value.get("tech_param_id")) == tech_id


async def open_catalog_specs(page: Page) -> None:
    """Открывает панель характеристик и пишет в лог этап, на котором возник сбой.

    :param page: Страница площадки.
    """
    step = "ожидание кнопки"
    try:
        button = page.get_by_role("button", name="Все характеристики", exact=True).first
        await button.wait_for(state="visible", timeout=10000)
        step = "закрытие перекрывающего окна"
        closer = page.get_by_test_id("modalCloser")
        if await closer.count() and await closer.first.is_visible():
            await closer.first.click(timeout=2000)
        step = "нажатие кнопки"
        await button.click(timeout=10000)
        step = "загрузка характеристик"
        options = page.locator('[class*="ModificationInfo__optionName-"]')
        await options.first.wait_for(state="visible", timeout=10000)
        log.info("Auto.ru: характеристики открыты url=%s count=%s", page.url, await options.count())
    except PlaywrightError as exc:
        log.info(
            "Auto.ru: не удалось открыть полный список характеристик url=%s этап=%s ошибка=%s",
            page.url,
            step,
            type(exc).__name__,
        )


async def open_equipment_options(page: Page) -> list[str]:
    """Читает панель каталога комплектаций, не смешивая её с оснащением продавца.

    :param page: Страница площадки.
    :returns: Варианты оснащения.
    """
    try:
        control = page.get_by_role("button", name="Все опции", exact=True)
        # На части карточек кнопка появляется уже после DOMContentLoaded.
        try:
            await control.first.wait_for(state="visible", timeout=2000)
        except PlaywrightTimeoutError:
            return []
        await control.first.click(timeout=5000)
        panel = page.locator('[role="dialog"] [class*="CardComplectationCurtain-"]')
        options = panel.locator(
            '[class*="ComplectationOptions__groupOption-"] [class*="ListItem2__listText-"]'
        )
        await options.first.wait_for(state="visible", timeout=5000)
        result = list(
            dict.fromkeys(
                " ".join(item.split()) for item in await options.all_text_contents() if item.strip()
            )
        )[:200]
        try:
            await page.keyboard.press("Escape")
            try:
                await panel.first.wait_for(state="hidden", timeout=1000)
            except PlaywrightTimeoutError:
                await panel.get_by_test_id("Curtain__closer").click(timeout=2000)
        except PlaywrightError:
            log.info("Auto.ru: не удалось закрыть список опций url=%s", page.url)
        log.info("Auto.ru: опции комплектации получены url=%s count=%s", page.url, len(result))
        return result
    except PlaywrightError as exc:
        log.info(
            "Auto.ru: не удалось открыть список опций url=%s ошибка=%s",
            page.url,
            type(exc).__name__,
        )
        return []


class VisibleAutoRuLoader:
    """Загружает Auto.ru в видимом Chromium и собирает каталог.

    :ivar pinned_ip: Зафиксированный IP-адрес.
    :ivar _batch: Партия для совместной обработки.
    :ivar _shared: Общие ресурсы партии.
    :ivar _pages_loaded: Число загруженных страниц.
    :ivar _lock: Блокировка совместного доступа.
    """

    def __init__(self, *, pinned_ip: str | None = None) -> None:
        """Запоминает необязательный проверенный IP.

        :param pinned_ip: Зафиксированный IP-адрес.
        """
        self.pinned_ip = pinned_ip
        self._batch: AsyncExitStack | None = None
        self._shared: BrowserContext | None = None
        self._pages_loaded = 0
        self._lock = asyncio.Lock()

    async def load(
        self,
        url: str,
        *,
        validate: Callable[[AutoRuPage], None] | None = None,
    ) -> AutoRuPage:
        """Открывает страницу и возвращает HTML с характеристиками каталога.

        :param url: Адрес ресурса.
        :param validate: Проверка загруженных данных.
        :returns: Содержимое страницы Авто.ру.
        """
        guard = BrowserPageLoader(host="auto.ru", label="Auto.ru")
        guard.check_url(url)
        async with self._context() as context:
            pending: set[asyncio.Task] = set()
            existing = list(context.pages)
            try:
                result = await self._load_page(context, guard, url, pending)
                if validate is not None:
                    validate(result)
                return result
            except Exception:
                await self._save_error_screenshot(context)
                raise
            finally:
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                if self._batch:
                    for page in context.pages:
                        if page not in existing:
                            with suppress(PlaywrightError):
                                await page.close()

    @asynccontextmanager
    async def batch(self) -> AsyncIterator[None]:
        """Переиспользует Chromium для последовательных страниц, освобождает профиль при отмене.

        :yields: Управление на время действия контекста.
        """
        if self.pinned_ip or self._batch is not None:
            yield
            return
        async with AsyncExitStack() as stack:
            self._batch = stack
            try:
                yield
            finally:
                self._batch = None
                self._shared = None

    @asynccontextmanager
    async def _context(self) -> AsyncIterator[BrowserContext]:
        """Запускает контекст по требованию и сбрасывает повреждённую сессию перед повтором.

        :yields: Контекст браузера на время операции.
        :raises ProviderUnavailable: Площадка не вернула пригодный ответ.
        """
        try:
            if self._batch is None:
                async with self._open() as context:
                    yield context
                return
            async with self._lock:
                if self._shared is None:
                    self._shared = await self._batch.enter_async_context(self._open())
                    self._pages_loaded = 0
                self._pages_loaded += 1
                try:
                    yield self._shared
                except (PlaywrightError, asyncio.CancelledError):
                    self._shared = None
                    raise
                finally:
                    reached_limit = self._pages_loaded >= get_settings().browser_session_max_pages
                    if self._shared is None or reached_limit:
                        self._shared = None
                        await self._batch.aclose()
        except PlaywrightError as exc:
            raise ProviderUnavailable(
                f"Auto.ru: ошибка браузера ({type(exc).__name__})",
                reason=ProviderFailure.BROWSER,
            ) from exc

    @asynccontextmanager
    async def _open(self) -> AsyncIterator[BrowserContext]:
        """Открывает временный либо сохраняемый контекст с настройками текущего транспорта.

        :yields: Контекст браузера на время операции.
        :raises ProviderUnavailable: Площадка не вернула пригодный ответ.
        """
        settings = get_settings()
        try:
            async with async_playwright() as playwright:
                args = marketplace_browser_args(settings.browser_disk_cache_mib)
                if self.pinned_ip:
                    address = f"[{self.pinned_ip}]" if ":" in self.pinned_ip else self.pinned_ip
                    static_ip = await resolve_static_host()
                    static_address = f"[{static_ip}]" if ":" in static_ip else static_ip
                    args += [
                        f"--host-resolver-rules=MAP auto.ru {address}, "
                        f"MAP st.avto.ru {static_address}, MAP * ~NOTFOUND",
                        "--no-proxy-server",
                        "--disable-quic",
                        "--disable-webrtc",
                    ]
                proxy: ProxySettings | None = None
                if settings.auto_ru_proxy_server and not self.pinned_ip:
                    proxy = {
                        "server": settings.auto_ru_proxy_server,
                        "username": settings.auto_ru_proxy_username,
                        "password": settings.auto_ru_proxy_password.get_secret_value(),
                    }
                async with auto_ru_browser_context(
                    playwright.chromium,
                    executable_path=settings.browser_executable_path or "/usr/bin/chromium",
                    args=args,
                    proxy=proxy,
                    profile_path="" if self.pinned_ip else settings.auto_ru_browser_profile_path,
                ) as context:
                    yield context
        except PlaywrightError as exc:
            raise ProviderUnavailable(
                f"Auto.ru: ошибка браузера ({type(exc).__name__})",
                reason=ProviderFailure.BROWSER,
            ) from exc

    async def _save_error_screenshot(self, context: BrowserContext) -> None:
        """Сохраняет открытый экран при сбое, не подменяя исходное исключение.

        :param context: Контекст браузера.
        """
        if not context.pages:
            return
        path = screenshot_path("auto_ru-error")
        if path is None:
            return
        page = context.pages[-1]
        try:
            filters = page.get_by_text("Все фильтры", exact=True).first
            if await filters.is_visible():
                await filters.click(timeout=2000)
        except PlaywrightError as exc:
            log.warning("Browser error screenshot filters unavailable: %s", type(exc).__name__)
        try:
            await page.screenshot(path=str(path), timeout=5000, full_page=True)
            log.info("Browser error screenshot saved: %s", path.name)
        except (PlaywrightError, OSError) as exc:
            log.warning("Browser error screenshot failed: %s", type(exc).__name__)

    async def _load_page(
        self,
        context: BrowserContext,
        guard: BrowserPageLoader,
        url: str,
        pending: set[asyncio.Task],
    ) -> AutoRuPage:
        """Загружает страницу и собирает характеристики в открытом контексте.

        :param context: Контекст браузера.
        :param guard: Механизм синхронизации.
        :param url: Адрес ресурса.
        :param pending: Ожидающие задания.
        :returns: Содержимое страницы Авто.ру.
        :raises ProviderAccessRestricted: Площадка ограничила доступ.
        :raises ProviderUnavailable: Площадка не вернула пригодный ответ.
        """
        await wait_for_marketplace("auto_ru", get_settings())
        page = await context.new_page()
        match = re.fullmatch(
            r"/cars/new/group/[a-z0-9_-]+/[a-z0-9_-]+/(\d+)/\d+/[0-9]+-[a-zA-Z0-9]+/",
            urlsplit(url).path,
        )
        tech_id = match[1] if match else None
        catalog: dict[str, str] = {}
        catalog_ready = asyncio.Event()

        async def capture_catalog(response: Response) -> None:
            """Разбирает подходящий ответ каталога и отмечает готовность характеристик.

            :param response: Ответ внешнего сервиса.
            """
            if not tech_id or not matches_catalog_request(
                response.url,
                response.request.method,
                response.status,
                response.request.post_data,
                tech_id,
            ):
                return
            try:
                body = await response.body()
                if len(body) > 1_000_000:
                    return
                catalog.update(parse_catalog_specs(json.loads(body)))
                if catalog:
                    catalog_ready.set()
            except (PlaywrightError, ValueError, UnicodeError):
                log.info("Auto.ru: не удалось разобрать ответ каталога url=%s", url)

        def on_response(response: Response) -> None:
            """Ставит разбор ответа каталога в очередь фоновых задач.

            :param response: Ответ внешнего сервиса.
            """
            if urlsplit(response.url).path != "/-/ajax/desktop-search/getCatalogTechInfo/":
                return
            task = asyncio.create_task(capture_catalog(response))
            pending.add(task)
            task.add_done_callback(pending.discard)

        if tech_id:
            page.on("response", on_response)
        if self.pinned_ip:

            async def restrict_request(route: Route) -> None:
                """Ограничивает запросы браузера проверенными адресами и типами ресурсов.

                :param route: Маршрут запроса.
                """
                if allowed_pinned_request(
                    route.request.url,
                    route.request.method,
                    route.request.resource_type,
                ):
                    await route.continue_()
                else:
                    await route.abort()

            await page.route("**/*", restrict_request)
            await page.route_web_socket("**/*", lambda ws: ws.close())
        response = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        guard.check_url(page.url)
        status = response.status if response else None
        title = await page.title()
        if is_access_challenge(title, page.url):
            raise ProviderAccessRestricted(
                "Auto.ru запросил проверку доступа",
                reason=ProviderFailure.CHALLENGE,
            )
        guard.check_http_status(status)
        catalog_equipment = []
        if "/cars/new/group/" in page.url or "/cars/used/sale/" in page.url:
            catalog_equipment = await open_equipment_options(page)
        # The site loads the catalog characteristics only after opening this panel.
        if tech_id:
            try:
                await asyncio.wait_for(catalog_ready.wait(), timeout=3)
            except TimeoutError:
                pass
        if catalog:
            log.info(
                "Auto.ru: характеристики получены из каталога url=%s count=%s",
                url,
                len(catalog),
            )
        elif "/cars/new/group/" in page.url or "/cars/used/sale/" in page.url:
            await open_catalog_specs(page)
        html = await page.content()
        if len(html.encode("utf-8")) > 8_000_000:
            raise ProviderUnavailable(
                "HTML Auto.ru превышает допустимый размер",
                reason=ProviderFailure.SIZE,
            )
        return AutoRuPage(html=html, catalog_specs=catalog, catalog_equipment=catalog_equipment)
