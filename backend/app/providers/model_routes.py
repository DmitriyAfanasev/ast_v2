"""Resolve marketplace model routes from links published on a brand page."""

import re
from typing import Literal
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from app.domain.mercedes import E_CLASS, e_class_search_indexes, is_e_class
from app.domain.schemas import CarSearchFilters
from app.providers.auto_ru_catalog import AUTO_RU_E_CLASS_INDEXES, AUTO_RU_MODELS
from app.providers.drom_catalog import DROM_MODELS


def catalog_model_path(
    brand: str | None,
    model: str | None,
    provider: Literal["auto_ru", "drom"],
) -> str | None:
    """Возвращает относительный путь из справочника выбранной площадки."""
    catalog = DROM_MODELS if provider == "drom" else AUTO_RU_MODELS
    if is_e_class(brand, model):
        model = E_CLASS
    return catalog.get((brand or "", model or ""))


def catalog_search_path(
    filters: CarSearchFilters,
    provider: Literal["auto_ru", "drom"],
) -> str | None:
    """Выбирает маршрут одного индекса на Авто.ру либо маршрут семейства."""
    if filters.generation_code and filters.brand == "Toyota" and filters.model == "Camry":
        return "toyota/camry"
    indexes = e_class_search_indexes(filters)
    if provider == "auto_ru" and len(indexes) == 1:
        if path := AUTO_RU_E_CLASS_INDEXES.get(indexes[0]):
            return path
    return catalog_model_path(filters.brand, filters.model, provider)


def _key(value: str) -> str:
    """Нормализует название марки или модели для сравнения."""
    return re.sub(r"[\s_-]+", "", value.casefold())


def find_model_route(
    html: str,
    *,
    brand: str,
    model: str,
    provider: str,
) -> str | None:
    """Ищет опубликованный площадкой маршрут модели в HTML."""
    host = "auto.drom.ru" if provider == "drom" else "auto.ru"
    base = f"https://{host}/"
    wanted = _key(model)
    found = set()
    for link in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        parts = urlsplit(urljoin(base, str(link["href"])))
        if parts.scheme != "https" or parts.netloc != host:
            continue
        if provider == "drom":
            match = re.fullmatch(rf"/(?:[a-z0-9-]+/)?{re.escape(brand)}/([a-z0-9_-]+)/", parts.path)
        else:
            match = re.fullmatch(
                rf"/(?:[a-z0-9_-]+/)?cars/{re.escape(brand)}/([a-z0-9_-]+)/(?:all|used|new)/",
                parts.path,
            )
        if not match:
            continue
        name = link.get_text(" ", strip=True)
        normalized = _key(name)
        if normalized not in {wanted, _key(brand) + wanted}:
            continue
        slug = match[1]
        if provider == "drom":
            found.add(f"{base}{brand}/{slug}/")
        else:
            found.add(f"{base}cars/{brand}/{slug}/")
    return found.pop() if len(found) == 1 else None
