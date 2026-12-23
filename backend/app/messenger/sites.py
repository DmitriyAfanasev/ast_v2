"""Настройки запуска и локаторы публичного интерфейса трёх площадок."""

import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import ProxySettings
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.domain.errors import InvalidListing
from app.domain.urls import validate_public_url
from app.messenger.protocol import Site
from app.parsers import auto_ru, avito, drom


class BrowserProxy(BaseModel):
    """Определяет HTTP-прокси одного браузера, исключая пароль из журналов."""

    model_config = ConfigDict(extra="forbid")
    server: str = Field(pattern=r"^https?://[^@/\s]+$")
    username: str = ""
    password: SecretStr = SecretStr("")

    def options(self) -> ProxySettings:
        """Передаёт авторизацию только явно выбранному прокси Playwright."""
        options: ProxySettings = {"server": self.server}
        if self.username:
            options["username"] = self.username
            options["password"] = self.password.get_secret_value()
        return options


class BrowserSettings(BaseSettings):
    """Настраивает только локальное рабочее место, независимо от профилей поиска."""

    model_config = SettingsConfigDict(env_file=".env", env_prefix="MESSENGER_", extra="ignore")
    server: str = "http://127.0.0.1:8080"
    profiles: Path = Path.home() / ".cache" / "ast-leasing" / "messenger"
    executable: str = ""
    avito_url: str = "https://www.avito.ru/profile/messenger"
    auto_ru_url: str = "https://auto.ru/"
    drom_url: str = "https://auto.drom.ru/"
    selectors: dict[Site, dict[str, str]] = {}
    proxies: dict[Site, BrowserProxy] = {}
    displays: dict[Site, str] = {}
    server_socket: Path | None = None

    def browser_env(self, site: Site) -> dict[str, str | float | bool] | None:
        """Выбирает экран площадки и исключает параметры прокси из окружения Chromium."""
        if site not in self.displays and not self.proxies:
            return None
        env: dict[str, str | float | bool] = {
            k: v for k, v in os.environ.items() if k.upper() != "MESSENGER_PROXIES"
        }
        if site in self.displays:
            env["DISPLAY"] = self.displays[site]
        return env

    def start_url(self, site: Site) -> str:
        """Проверяет домен стартовой страницы до открытия профиля."""
        url = {
            Site.AVITO: self.avito_url,
            Site.AUTO_RU: self.auto_ru_url,
            Site.DROM: self.drom_url,
        }[site]
        if not is_site(site, url):
            raise InvalidListing("Проверьте адрес входа в настройках площадки")
        return url


def is_site(site: Site, url: str) -> bool:
    """Разрешает чтение чата только на HTTPS-страницах выбранной площадки."""
    try:
        host = urlsplit(validate_public_url(url)).hostname or ""
    except InvalidListing:
        return False
    domain = {Site.AVITO: "avito.ru", Site.AUTO_RU: "auto.ru", Site.DROM: "drom.ru"}[site]
    return host == domain or host.endswith("." + domain)


def listing_url(site: Site, url: str) -> str:
    """Принимает только прямую ссылку на автомобиль и удаляет метки перехода."""
    if not is_site(site, url):
        raise InvalidListing("Проверьте площадку и ссылку на автомобиль")
    validator = {
        Site.AVITO: avito.validate_listing_url,
        Site.AUTO_RU: auto_ru.validate_listing_url,
        Site.DROM: drom.validate_listing_url,
    }[site]
    return validator(url)


class Selectors(BaseModel):
    """Ограничивает чтение и ввод элементами мессенджера."""

    model_config = ConfigDict(extra="forbid")
    row: str
    title: str = '[data-testid="chat-title"], [data-role="title"], .ChatListItem__title'
    subject: str = '[data-testid="chat-subject"], [data-role="subject"], .ChatListItem__subtitle'
    preview: str = '[data-testid="last-message"], .ChatListItem__lastMessage'
    time: str = 'time, [data-testid="message-time"], [data-marker="channels/channel-datetime"]'
    active: str = (
        '[aria-selected="true"], [aria-current="page"], [data-active="true"], '
        '.ChatListItem_active, .ChatListItem_selected, [class*="__item_active"]'
    )
    unread: str = '[data-unread="true"], [data-testid="unread"], [data-marker="channels/unread"]'
    empty: str = '[data-testid="empty-chats"], .ChatList__empty, [data-marker="channels/empty"]'
    message: str = '[data-message-id], [data-testid="chat-message"], .ChatMessage'
    body: str = '[data-testid="message-text"], .ChatMessage__text, [data-marker="messageText"]'
    out: str = '[data-direction="out"], [data-own="true"], .ChatMessage_outgoing'
    incoming: str = '[data-direction="in"], [data-own="false"], .ChatMessage_incoming'
    editor: str = (
        'textarea[placeholder*="сообщени" i], [contenteditable="true"][role="textbox"]'
        '[aria-label*="сообщени" i], .ChatInput textarea, [data-testid="chat-input"] textarea'
    )
    send: str = (
        'button[aria-label="Отправить"], button[aria-label="Отправить сообщение"], '
        'button[data-testid="send-message"], .ChatInput__send'
    )
    login: str = (
        'input[type="password"], input[autocomplete="one-time-code"], '
        'input[autocomplete="username"], [data-marker="header/login-button"], '
        '[data-testid="login-form"], .Header__loginButton, [data-ftid="component_header_login"]'
    )
    challenge: str = 'iframe[src*="captcha"], input[name="captcha"], [data-testid="captcha"]'


def locators(site: Site, settings: BrowserSettings) -> Selectors:
    """Накладывает местные поправки на разметку площадки без исполнения внешнего кода."""
    common = "[data-chat-id], [data-room-id], [data-conversation-id], [data-dialog-id]"
    match site:
        case Site.AVITO:
            defaults = Selectors(
                row='[data-marker="channels/channel"]',
                title='[data-marker="channels/user-title"]',
                subject='[data-marker="channels/item-title"]',
                preview='[data-marker="channels/last-message"]',
                message='[data-marker="message"]',
                body='[data-marker="messageText"], [data-marker="message/text"]',
                editor=Selectors(row=common).editor
                + ', textarea[data-marker="message-input"], [data-marker="message-input"] textarea'
                + ', form[data-marker="reply"] textarea[data-marker="reply/input"]',
                send=Selectors(row=common).send
                + ', [data-marker="send-button"]'
                + ', form[data-marker="reply"] [data-marker="reply/send"]'
                + ', form[data-marker="reply"] [data-marker="reply/sendMessage"]',
            )
        case Site.AUTO_RU:
            base = Selectors(row=common)
            fallback = common + ', .ChatListItem, .ChatList__item, a[href*="/chats/"]'
            defaults = Selectors(
                row='[data-testid="chat-list-root"] [class*="ChatSnippet2-"], '
                + f'body:not(:has([data-testid="chat-list-root"])) :is({fallback})',
                title=base.title + ', [class*="ChatSnippet2__userName-"]',
                subject=base.subject + ', [class*="ChatSnippet2__mmm-"]',
                preview=base.preview + ', [class*="ChatSnippet2__message-"]',
                time=base.time + ', [class*="ChatSnippet2__date-"], [class*="ChatMessage__time-"]',
                active=base.active + ', [class*="ChatSnippet2_selected-"]',
                unread=base.unread
                + ', [class*="ChatSnippet2_unread-"], [class*="ChatSnippet2__unread"]',
                message=base.message + ', [class*="ChatMessages-"] [class*="ChatMessage-"]',
                body=base.body + ', [class*="ChatMessage__text-"]',
                out=base.out + ', [class*="ChatMessage_sent-"]',
                incoming=base.incoming + ', [class*="ChatMessage_received-"]',
                editor=base.editor
                + ', [data-testid="chat-input-root"] textarea[class*="ChatInput__textarea-"]',
                send=base.send
                + ', [data-testid="chat-input-root"] [class*="ChatInput__sendButton-"]',
            )
        case Site.DROM:
            base = Selectors(row=common)
            fallback = common + ', [data-ftid="chat-item"], a[href*="/dialog/"], a[href*="/chat/"]'
            defaults = Selectors(
                row=".dialog-list .dialog-brief[data-dialog-id], "
                + f"body:not(:has(.dialog-list)) :is({fallback})",
                title=base.title + ", .dialog-brief__interlocutor",
                preview=base.preview + ", .dialog-brief__latest_msg",
                time=base.time + ", .bzr-dialog__message-dt",
                empty=base.empty + ", .emptyPersonal.emptyMessages",
                message=".bzr-dialog__msg-container > .bzr-dialog__message, "
                + f"body:not(:has(.bzr-dialog__msg-container)) :is({base.message})",
                body=base.body + ", .bzr-dialog__body-copy",
                out=base.out + ", .bzr-dialog__message_out",
                incoming=base.incoming + ", .bzr-dialog__message_in",
                editor=base.editor + ", form.dialogForm textarea.bzr-dialog__panel-textarea",
                send=base.send + ', form.dialogForm button.bzr-dialog__panel-submit[type="submit"]',
            )
    return Selectors.model_validate({**defaults.model_dump(), **settings.selectors.get(site, {})})
