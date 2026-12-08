"""Проверка ссылок и адресов поиска объявлений Avito."""

import re
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

from app.domain.errors import InvalidListing
from app.domain.schemas import CarSearchFilters
from app.domain.urls import validate_public_url

BASE_URL = "https://www.avito.ru"


def build_search_url(
    filters: CarSearchFilters,
) -> str:
    """Составляет поисковый запрос по марке и модели без неподтверждённых фильтров."""
    identity = " ".join(part.strip() for part in (filters.brand, filters.model) if part and part.strip())
    if not identity:
        raise InvalidListing("Для поиска Avito нужна марка или модель")
    return f"{BASE_URL}/rossiya/avtomobili?{urlencode({'q': identity})}"


def validate_listing_url(
    value: str,
) -> str:
    """Возвращает каноническую ссылку на автомобиль Avito или отклоняет её."""
    absolute = urljoin(BASE_URL, value)
    parts = urlsplit(validate_public_url(absolute))
    if parts.hostname not in {"www.avito.ru", "avito.ru"}:
        raise InvalidListing("Нужна ссылка на автомобиль Avito")
    if not re.fullmatch(r"/[a-z0-9_-]+/avtomobili/[a-z0-9_-]+_\d+", parts.path, re.I):
        raise InvalidListing("Некорректная ссылка на автомобиль Avito")
    return urlunsplit(("https", "www.avito.ru", parts.path, "", ""))
