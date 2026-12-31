"""Проверка и нормализация ссылок на площадки, поддерживаемые в заявках."""

from collections.abc import Callable
from urllib.parse import urlsplit

from app.domain.errors import InvalidListing
from app.domain.listing_urls import AVITO_HOSTS, auto_ru_url, avito_url, drom_url
from app.domain.urls import validate_public_url


def resolve_link(url: str) -> tuple[str, str]:
    """Определяет площадку и нормализует URL конкретного объявления.

    :param url: Адрес ресурса.
    :returns: Площадка и проверенная ссылка.
    :raises InvalidListing: Карточка не соответствует требованиям к объявлению.
    """
    try:
        host = urlsplit(validate_public_url(url)).hostname or ""
    except InvalidListing as exc:
        raise InvalidListing(
            "Укажите корректную HTTPS-ссылку на объявление Авто.ру, Авито или Дрома.",
        ) from exc
    validate: Callable[[str], str]
    if host == "auto.ru":
        platform, name, validate = "auto_ru", "Auto.ru", auto_ru_url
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
