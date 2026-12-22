"""Настройки запуска и локаторы публичного интерфейса трёх площадок."""

from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.domain.errors import InvalidListing
from app.domain.urls import validate_public_url
from app.messenger.protocol import Site
from app.parsers import auto_ru, avito, drom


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
                editor=Selectors(row=common).editor
                + ', textarea[data-marker="message-input"], [data-marker="message-input"] textarea',
                send=Selectors(row=common).send + ', [data-marker="send-button"]',
            )
        case Site.AUTO_RU:
            defaults = Selectors(
                row=common + ', .ChatListItem, .ChatList__item, a[href*="/chats/"]',
            )
        case Site.DROM:
            defaults = Selectors(
                row=common + ', [data-ftid="chat-item"], a[href*="/dialog/"], a[href*="/chat/"]',
            )
    return Selectors.model_validate({**defaults.model_dump(), **settings.selectors.get(site, {})})
