"""Управление видимыми окнами площадок и чтение только элементов переписки."""

import asyncio
import logging
import re
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe

from playwright.async_api import BrowserContext, BrowserType, Frame, Locator, Page
from playwright.async_api import Error as BrowserError
from playwright.async_api import TimeoutError as BrowserTimeout

from app.domain.errors import InvalidListing, StateConflict
from app.messenger.protocol import Account, Command, Dialog, Message, Site, Snapshot
from app.messenger.sites import BrowserSettings, is_site, listing_url, locators
from app.providers.base import ProviderUnavailable
from app.providers.browser_profile import lock_browser_profile

log = logging.getLogger(__name__)
DOM = Path(__file__).with_name("dom.js").read_text(encoding="utf-8")
CHECK_CHAT = "Диалог изменился. Откройте его заново и проверьте историю."
CHECK_SEND = "Отправка не подтверждена. Проверьте историю на площадке перед повтором."


@dataclass(frozen=True)
class Outcome:
    """Различает подтверждённое появление текста и подсказку оператору."""

    notice: str = ""
    sent: bool = False


class View(Account):
    """Дополняет список чатов локальным состоянием активного диалога."""

    document_id: float
    recipient: str
    active: str
    messages: list[Message]
    writable: bool
    draft: bool


@dataclass(frozen=True)
class ChatTab:
    """Связывает отдельную вкладку Авито с проверенной строкой списка."""

    page: Page
    url: str
    identity: str


@dataclass
class Reply:
    """Привязывает разовое разрешение ответа к окну и прочитанной версии переписки."""

    frame: Frame
    document_id: float
    url: str
    identity: str
    recipient: str
    messages: list[Message]
    revision: str


class Window:
    """Управляет одним изолированным профилем и сериализованными действиями оператора."""

    def __init__(self, site: Site, config: BrowserSettings) -> None:
        """Готовит локаторы и состояние без запуска Chrome."""
        self.site = site
        self.config = config
        self.selectors = locators(site, config).model_dump()
        self.stack = AsyncExitStack()
        self.context: BrowserContext | None = None
        self.listing: Page | None = None
        self.chat_tab: ChatTab | None = None
        self.reply: Reply | None = None
        self.salt = token_urlsafe()
        self.pending: tuple[str, str] | None = None

    async def close(self) -> None:
        """Завершает процесс браузера, сохраняя профиль и освобождая блокировку."""
        self.context = None
        self.reply = None
        self.listing = None
        self.chat_tab = None
        await self.stack.aclose()

    async def open(self, chromium: BrowserType, directory: Path) -> None:
        """Открывает видимое окно входа или выводит существующий чат на передний план."""
        if self.context and self.context.pages:
            frame, view = await self._find()
            page = frame.page if frame else self.context.pages[0]
            if self.site == Site.AUTO_RU and not frame and view and view.state == "unknown":
                await self._open_inbox(page, page.url)
            await page.bring_to_front()
            return
        await self.close()
        url = self.config.start_url(self.site)
        profile = directory / self.site.value
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(lock_browser_profile(str(profile), timeout_seconds=1))
            proxy = self.config.proxies.get(self.site)
            context = await chromium.launch_persistent_context(
                profile,
                executable_path=self.config.executable or None,
                channel=None if self.config.executable else "chrome",
                headless=False,
                chromium_sandbox=True,
                proxy=proxy.options() if proxy else None,
                env=self.config.browser_env(self.site),
                locale="ru-RU",
                accept_downloads=False,
                timeout=12000,
            )
            stack.push_async_callback(context.close)
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto(url, wait_until="commit", timeout=10000)
            with suppress(TimeoutError):
                async with asyncio.timeout(16):
                    await self._open_inbox(page, url)
            self.stack = stack.pop_all()
            self.context = context
            self.salt = token_urlsafe()
            self.pending = None

    async def _open_inbox(self, page: Page, url: str) -> None:
        """Открывает меню чатов на штатной главной странице без выбора собеседника."""
        if not is_site(self.site, page.url):
            return
        if self.site == Site.DROM and url == "https://auto.drom.ru/":
            menu = page.locator('a[data-ftid="component_header_my-messages"]:visible')
        elif self.site == Site.AUTO_RU and url == "https://auto.ru/":
            menu = page.get_by_role(
                "button",
                name=re.compile(r"^(Сообщения|Чаты|Переписка)(\s*\d+)?$", re.IGNORECASE),
            )
        else:
            return
        with suppress(BrowserTimeout):
            login = page.locator(f":is({self.selectors['login']}):visible")
            await menu.or_(login).first.wait_for(
                state="visible",
                timeout=6500,
            )
            if await menu.count() != 1 or not is_site(self.site, page.url):
                return
            if self.site == Site.AUTO_RU:
                await self._open_auto_ru_chats(page, menu)
            else:
                await menu.click(timeout=2600)

    async def _open_auto_ru_chats(self, page: Page, menu: Locator) -> None:
        """Дожидается панели и закрывает только рекламное окно, в том числе запоздалое."""
        panel = page.locator('[data-testid="chat-list-root"]:visible')
        promo = page.locator('.Modal_visible:has([class*="AdminsMarketingPopup__"]):visible')
        if not await panel.count() and not await promo.count():
            # Кнопка появляется раньше, чем Авто.ру подключает обработчик нажатия.
            with suppress(BrowserTimeout):
                await menu.click(timeout=3000)
            with suppress(BrowserTimeout):
                await panel.or_(promo).first.wait_for(state="visible", timeout=6500)
        if not is_site(self.site, page.url):
            return
        modals = page.locator(".Modal_visible:visible")
        if await promo.count() == 1 and await modals.count() == 1:
            await page.keyboard.press("Escape")
            await promo.wait_for(state="hidden", timeout=1400)
        if not await panel.count() and not await modals.count() and is_site(self.site, page.url):
            await menu.click(timeout=2600)

    async def show_listing(self, url: str) -> None:
        """Открывает автомобиль для первого обращения, не отправляя сообщений."""
        target = listing_url(self.site, url)
        if not self.context or not self.context.pages:
            raise StateConflict("Сначала откройте площадку")
        if not self.listing or self.listing.is_closed():
            self.listing = await self.context.new_page()
        await self.listing.goto(target, wait_until="commit", timeout=10000)
        await self.listing.bring_to_front()

    def _thread_id(self, identity: str) -> str:
        """Заменяет внутренний адрес чата идентификатором текущего окна."""
        return sha256((self.salt + identity).encode()).hexdigest()

    def _trusted(self, frame: Frame) -> bool:
        """Отсекает вкладки сторонних сайтов и фреймы, встроенные чужой страницей."""
        return is_site(self.site, frame.page.url) and is_site(self.site, frame.url)

    def _chat_identity(self, frame: Frame) -> str:
        """Разрешает чтение отдельной вкладки только пока её адрес совпадает со ссылкой."""
        tab = self.chat_tab
        if tab and frame is tab.page.main_frame and frame.url == tab.url:
            return tab.identity
        return ""

    async def _view(self, frame: Frame) -> View:
        """Считывает только видимые диалоги и активную историю без полей авторизации."""
        if not self._trusted(frame):
            raise StateConflict(CHECK_CHAT)
        data = await frame.evaluate(
            DOM,
            {
                "selectors": self.selectors,
                "action": "sync",
                "url": frame.url,
                "channel": self._chat_identity(frame),
            },
        )
        if data is None:
            raise StateConflict(CHECK_CHAT)
        return View(site=self.site, **data)

    async def _find(self) -> tuple[Frame | None, View | None]:
        """Ищет вкладку сообщений, включая варианты с отдельным фреймом мессенджера."""
        if not self.context:
            return None, None
        fallback: View | None = None
        for page in reversed(self.context.pages):
            if self.chat_tab and page is self.chat_tab.page:
                continue
            for frame in page.frames:
                if not self._trusted(frame):
                    continue
                try:
                    view = await self._view(frame)
                except (BrowserError, StateConflict):
                    continue
                if view.state == "ready":
                    return frame, view
                if not fallback or view.state in {"check", "restricted", "login"}:
                    fallback = view
        return None, fallback

    async def _resolve(self, thread: str) -> tuple[Frame, str, View]:
        """Отклоняет устаревшие ключи после смены окна, профиля или собеседника."""
        frame, view = await self._find()
        if frame and view:
            for row in view.threads:
                if self._thread_id(row.id) == thread:
                    return frame, row.id, view
        raise StateConflict(CHECK_CHAT)

    async def _dialog(self, frame: Frame, identity: str, view: View) -> tuple[Frame, View]:
        """Сверяет активный чат с актуальной строкой списка перед ответом или чтением."""
        tab = self.chat_tab
        if tab and tab.identity == identity:
            if tab.page.is_closed() or tab.page.url != tab.url:
                return frame, view
            frame = tab.page.main_frame
            view = await self._view(frame)
        return frame, view

    async def _open_channel(self, url: str, identity: str) -> Frame:
        """Сохраняет список Авито в первой вкладке при открытии проверенной ссылки."""
        if (
            self.site != Site.AVITO
            or not self.context
            or not re.fullmatch(r"https://www\.avito\.ru/profile/messenger/channel/[\w.~-]+/?", url)
        ):
            raise StateConflict(CHECK_CHAT)
        tab = self.chat_tab
        if tab and not tab.page.is_closed() and tab.page.url == tab.url:
            if tab.url == url and tab.identity == identity:
                await tab.page.bring_to_front()
                return tab.page.main_frame
            if (await self._view(tab.page.main_frame)).draft:
                raise StateConflict("Сначала проверьте черновик в открытом диалоге Авито.")
            await tab.page.close()
        page = await self.context.new_page()
        self.chat_tab = ChatTab(page, url, identity)
        await page.goto(url, wait_until="commit", timeout=10000)
        return page.main_frame

    async def select(self, thread: str) -> None:
        """Открывает чат только по свежей строке списка, не по её позиции."""
        self.reply = None
        frame, identity, current = await self._resolve(thread)
        opened = await frame.evaluate(
            DOM,
            {
                "selectors": self.selectors,
                "action": "read",
                "key": identity,
                "url": frame.url,
                "documentId": current.document_id,
            },
        )
        if isinstance(opened, str):
            frame = await self._open_channel(opened, identity)
        if opened:
            for _ in range(44):
                await asyncio.sleep(0.25)
                try:
                    view = await self._view(frame)
                except BrowserError:
                    continue
                if view.active == identity and (view.messages or view.writable):
                    return
        raise StateConflict("Откройте диалог в окне площадки и обновите список.")

    async def send(self, command: Command) -> Outcome:
        """Однократно нажимает отправку после сверки окна, адресата, текста и истории."""
        reply, self.reply = self.reply, None
        if not reply or reply.revision != command.revision:
            raise StateConflict(CHECK_CHAT)
        frame, identity, view = await self._resolve(command.thread)
        frame, view = await self._dialog(frame, identity, view)
        if (
            frame is not reply.frame
            or view.document_id != reply.document_id
            or frame.url != reply.url
            or identity != reply.identity
            or view.recipient != reply.recipient
            or view.active != identity
            or reply.messages != view.messages
            or view.draft
            or not view.writable
        ):
            raise StateConflict(CHECK_CHAT)
        if self.pending == (identity, command.text):
            raise StateConflict(CHECK_SEND)
        args = {
            "selectors": self.selectors,
            "key": identity,
            "url": reply.url,
            "documentId": reply.document_id,
            "recipient": reply.recipient,
            "channel": self._chat_identity(frame),
        }
        handle = await frame.evaluate_handle(DOM, {**args, "action": "prepare"})
        try:
            editor = handle.as_element()
            if not editor:
                raise StateConflict(CHECK_CHAT)
            await editor.fill(command.text, timeout=3000)
        finally:
            await handle.dispose()
        if not self._trusted(frame) or frame.url != reply.url:
            raise StateConflict(CHECK_CHAT)
        self.pending = (identity, command.text)
        clicked = await frame.evaluate(
            DOM,
            {**args, "action": "submit", "text": command.text},
        )
        if not clicked:
            self.pending = None
            raise StateConflict("Проверьте черновик в окне площадки. Кнопка не нажата.")
        for _ in range(12):
            await asyncio.sleep(0.3)
            updated = await self._view(frame)
            if updated.active != identity or updated.recipient != reply.recipient:
                break
            if (
                updated.messages
                and updated.messages != view.messages
                and updated.messages[-1].text == command.text
                and updated.messages[-1].direction != "in"
                and not updated.draft
            ):
                self.pending = None
                return Outcome("Текст появился в истории диалога.", sent=True)
        return Outcome(CHECK_SEND)

    async def snapshot(self, thread: str) -> tuple[Account, Dialog | None]:
        """Возвращает видимые строки и только явно запрошенную историю."""
        if not self.context or not self.context.pages:
            self.reply = None
            return Account(site=self.site, state="closed"), None
        frame, view = await self._find()
        if not frame or not view:
            self.reply = None
            return Account(site=self.site, state=view.state if view else "unknown"), None
        account = Account(
            site=self.site,
            state=view.state,
            threads=[
                row.model_copy(update={"id": self._thread_id(row.id)}) for row in view.threads
            ],
        )
        if thread:
            for row in view.threads[:80]:
                if self._thread_id(row.id) == thread:
                    frame, view = await self._dialog(frame, row.id, view)
                    break
        if not thread or not view.active or self._thread_id(view.active) != thread:
            self.reply = None
            return account, None
        revision = ""
        if view.writable and not view.draft:
            previous = self.reply
            if (
                previous
                and previous.frame is frame
                and previous.document_id == view.document_id
                and previous.url == frame.url
                and previous.identity == view.active
                and previous.recipient == view.recipient
                and previous.messages == view.messages
            ):
                revision = previous.revision
            else:
                revision = token_urlsafe()
            self.reply = Reply(
                frame,
                view.document_id,
                frame.url,
                view.active,
                view.recipient,
                view.messages,
                revision,
            )
        else:
            self.reply = None
        return account, Dialog(
            site=self.site,
            thread=thread,
            messages=view.messages,
            revision=revision,
        )


class DesktopInbox:
    """Обслуживает по одному окну на площадку и изолирует сбои отдельных браузеров."""

    def __init__(
        self,
        config: BrowserSettings,
        chromium: BrowserType,
        directory: Path,
    ) -> None:
        """Разделяет профили площадок внутри каталога оператора."""
        self.windows = {site: Window(site, config) for site in Site}
        self.chromium = chromium
        self.directory = directory

    async def close(self) -> None:
        """Дожидается закрытия всех профилей, в том числе при обрыве связи."""
        async with AsyncExitStack() as stack:
            for window in self.windows.values():
                stack.push_async_callback(window.close)

    async def _act(self, command: Command) -> Outcome:
        """Выполняет только явно выбранную оператором операцию."""
        if not command.site:
            return Outcome()
        window = self.windows[command.site]
        match command.action:
            case "open":
                await window.open(self.chromium, self.directory)
            case "close":
                await window.close()
            case "listing":
                await window.show_listing(command.url)
                return Outcome("Карточка открыта. Первое сообщение отправьте на площадке.")
            case "read":
                await window.select(command.thread)
            case "send":
                return await window.send(command)
        return Outcome()

    async def execute(self, command: Command) -> Snapshot:
        """Обновляет единый список после операции, не повторяя её при ошибке."""
        try:
            outcome = await self._act(command)
        except (StateConflict, InvalidListing) as exc:
            outcome = Outcome(str(exc))
        except (BrowserError, ProviderUnavailable, OSError):
            log.warning("Сбой окна площадки site=%s action=%s", command.site, command.action)
            outcome = Outcome(
                CHECK_SEND
                if command.action == "send"
                else "Не удалось открыть окно или прочитать страницу. Проверьте Chrome и профиль.",
            )
        result = Snapshot(accounts=[], notice=outcome.notice, sent=outcome.sent)
        for site, window in self.windows.items():
            try:
                account, dialog = await window.snapshot(
                    command.thread if site == command.site else "",
                )
            except (BrowserError, StateConflict):
                account, dialog = Account(site=site, state="error"), None
            result.accounts.append(account)
            if dialog:
                result.dialog = dialog
        return result
