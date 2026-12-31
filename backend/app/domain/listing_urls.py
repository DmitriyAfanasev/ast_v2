"""Правила канонизации ссылок без загрузки страниц площадок."""

import re
from urllib.parse import parse_qsl, urljoin, urlsplit, urlunsplit

from app.domain.errors import InvalidListing
from app.domain.urls import validate_public_url

AUTO_RU_SALE = re.compile(
    r"/cars/used/sale/([a-z0-9_-]+)/([a-z0-9_-]+)/([0-9]{8,16}-[a-zA-Z0-9]{6,32})/"
)

AUTO_RU_NEW = re.compile(
    r"/cars/new/group/([a-z0-9_-]+)/([a-z0-9_-]+)/[0-9]+/[0-9]+/"
    r"([0-9]{8,16}-[a-zA-Z0-9]{6,32})/"
)


def auto_ru_path(path: str) -> re.Match[str] | None:
    """Возвращает разобранный путь объявления Auto.ru.

    :param path: Путь к ресурсу.
    :returns: Совпадение с путём карточки Авто.ру, если есть, иначе None.
    """
    return AUTO_RU_SALE.fullmatch(path) or AUTO_RU_NEW.fullmatch(path)


def auto_ru_url(url: str) -> str:
    """Проверяет HTTPS-ссылку на объявление и удаляет трекеры.

    :param url: Адрес ресурса.
    :returns: Ссылка на Авто.ру.
    :raises InvalidListing: Нужна прямая HTTPS-ссылка на объявление Auto.ru без параметров.
    """
    validate_public_url(url, {"auto.ru"})
    parts = urlsplit(url)
    if (
        parts.netloc != "auto.ru"
        or any(
            not (key.startswith("utm_") or key in {"from", "ysclid", "yclid", "itemFrom"})
            for key, _ in parse_qsl(parts.query, keep_blank_values=True)
        )
        or not auto_ru_path(parts.path)
    ):
        raise InvalidListing("Нужна прямая HTTPS-ссылка на объявление Auto.ru без параметров")
    return urlunsplit(("https", "auto.ru", parts.path, "", ""))


AVITO_BASE = "https://www.avito.ru"

AVITO_HOSTS = frozenset({"www.avito.ru", "avito.ru", "m.avito.ru"})

AVITO_PATH = re.compile(
    r"/[a-z0-9_-]+/avtomobili/[a-z0-9_-]+(?:\.[a-z0-9_-]+)*_[0-9]{6,12}",
    re.I | re.ASCII,
)


def avito_url(value: str) -> str:
    """Возвращает каноническую ссылку на автомобиль Avito или отклоняет её.

    :param value: Исходное значение для проверки.
    :returns: Ссылка на Авито.
    :raises InvalidListing: Карточка не соответствует требованиям к объявлению.
    """
    absolute = urljoin(AVITO_BASE, value) if value.startswith("/") else value
    parts = urlsplit(validate_public_url(absolute))
    if parts.hostname not in AVITO_HOSTS:
        raise InvalidListing("Нужна ссылка на автомобиль Avito")
    path = parts.path.removesuffix("/")
    if not AVITO_PATH.fullmatch(path):
        raise InvalidListing("Некорректная ссылка на автомобиль Avito")
    return urlunsplit(("https", "www.avito.ru", path, "", ""))


DROM_SALE = re.compile(r"/(?:[a-z0-9-]+/)?[a-z0-9_-]+/[a-z0-9_~-]+/([0-9]{6,12})\.html")


def drom_url(url: str) -> str:
    """Проверяет HTTPS-ссылку на объявление Drom и приводит её к канону.

    :param url: Адрес ресурса.
    :returns: Ссылка на Дром.
    :raises InvalidListing: Карточка не соответствует требованиям к объявлению.
    """
    url = validate_public_url(url)
    parts = urlsplit(url)
    host = parts.hostname or ""
    if any(
        not (key.startswith("utm_") or key in {"from", "ysclid", "yclid"})
        for key, _ in parse_qsl(parts.query, keep_blank_values=True)
    ):
        raise InvalidListing("Нужна прямая ссылка на объявление Drom без параметров")
    path = parts.path
    if host != "auto.drom.ru":
        city = re.fullmatch(r"([a-z][a-z0-9-]*)\.drom\.ru", host)
        if (
            city is None
            or city[1] in {"www", "baza", "my", "api", "catalog", "forums", "moto", "truck"}
            or len(path.strip("/").split("/")) != 3
        ):
            raise InvalidListing("Нужна ссылка auto.drom.ru на легковой автомобиль")
        path = "/" + city[1] + path
    if not DROM_SALE.fullmatch(path):
        raise InvalidListing("Некорректная ссылка на объявление Drom")
    # Legacy city hosts are never fetched: network access stays on auto.drom.ru.
    return urlunsplit(("https", "auto.drom.ru", path, "", ""))
