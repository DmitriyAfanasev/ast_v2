"""Проверка и нормализация ссылок на площадки, поддерживаемые в заявках."""

from collections.abc import Callable
from urllib.parse import urlsplit

from app.domain.errors import InvalidListing
from app.domain.urls import validate_public_url
from app.parsers.auto_ru import validate_listing_url as auto_url
from app.parsers.avito import LISTING_HOSTS as AVITO_HOSTS
from app.parsers.avito import validate_listing_url as avito_url
from app.parsers.drom import validate_listing_url as drom_url


def resolve_link(
    url: str,
) -> tuple[str, str]:
    """Определяет площадку и нормализует URL конкретного объявления."""
    try:
        host = urlsplit(validate_public_url(url)).hostname or ""
    except InvalidListing as exc:
        raise InvalidListing(
            "Укажите корректную HTTPS-ссылку на объявление Авто.ру, Авито или Дрома.",
        ) from exc
    validate: Callable[[str], str]
    if host == "auto.ru":
        platform, name, validate = "auto_ru", "Auto.ru", auto_url
    elif host in AVITO_HOSTS:
        platform, name, validate = "avito", "Авито", avito_url
    elif host == "drom.ru" or host.endswith(".drom.ru"):
        platform, name, validate = "drom", "Дром", drom_url
    else:
        raise InvalidListing("Поддерживаются объявления Авто.ру, Авито и Дрома.")
    try:
        return platform, validate(url)
    except InvalidListing as exc:
        raise InvalidListing(
            f"Откройте объявление конкретного автомобиля на площадке «{name}» "
            "и скопируйте ссылку из адресной строки.",
        ) from exc
