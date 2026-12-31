"""Выбирает локальные маршруты и читает ссылки на модели со страниц площадок."""

import re
from typing import Literal
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from app.catalog.auto_ru_catalog import AUTO_RU_E_CLASS_INDEXES, AUTO_RU_MODELS
from app.catalog.drom_catalog import DROM_MODELS
from app.catalog.model_identity import resolve_catalog_model, variant_key
from app.domain.generation_catalog import model_generations
from app.domain.mercedes import (
    E_CLASS,
    e_class_search_indexes,
    g_class_amg_model,
    is_e_class,
)
from app.domain.schemas import CarSearchFilters
from app.domain.taxonomy import (
    ferrari_model_family,
    lexus_model_family,
    lexus_search_variant,
    model_comparison_key,
    normalize_brand,
)
from app.domain.vehicle_request import catalog_model_year

type Marketplace = Literal["auto_ru", "drom"]

_CATALOGS: dict[Marketplace, dict[tuple[str, str], str]] = {
    "auto_ru": AUTO_RU_MODELS,
    "drom": DROM_MODELS,
}
_MODEL_PATHS = {
    provider: {
        (brand, model_comparison_key(brand, model)): path
        for (brand, model), path in catalog.items()
    }
    for provider, catalog in _CATALOGS.items()
}
_BRAND_SLUGS = {
    provider: {brand: path.split("/", 1)[0] for (brand, _), path in catalog.items()}
    for provider, catalog in _CATALOGS.items()
}


def catalog_brand_slug(brand: str | None, provider: Marketplace) -> str | None:
    """Возвращает сегмент URL марки из справочника площадки.

    :param brand: Марка автомобиля.
    :param provider: Источник объявлений.
    :returns: Марка в формате каталога, если есть, иначе None.
    """
    return _BRAND_SLUGS[provider].get(normalize_brand(brand) or "")


def catalog_model_path(
    brand: str | None,
    model: str | None,
    provider: Marketplace,
    *,
    modification: str | None = None,
) -> str | None:
    """Возвращает относительный путь из справочника выбранной площадки.

    :param brand: Марка автомобиля.
    :param model: Модель автомобиля.
    :param provider: Источник объявлений.
    :param modification: Модификация автомобиля.
    :returns: Путь модели, если есть, иначе None.
    """
    brand = normalize_brand(brand)
    if not brand or not model:
        return None
    if is_e_class(brand, model):
        model = E_CLASS
    key = model_comparison_key(brand, model)
    paths = _MODEL_PATHS[provider]
    if brand == "Lexus" and (variant := lexus_search_variant(model, modification)):
        if path := paths.get((brand, variant)):
            return path
    elif brand == "Mercedes-Benz" and (variant := g_class_amg_model(model, modification)):
        if path := paths.get((brand, model_comparison_key(brand, variant))):
            return path
    elif modification and (variant := variant_key(brand, model, modification)):
        if path := paths.get((brand, variant)):
            return path
    if path := paths.get((brand, key)):
        return path
    if provider == "auto_ru" and brand == "Lexus" and (family := lexus_model_family(key)):
        return paths.get((brand, family))
    if provider == "auto_ru" and brand == "Ferrari" and (family := ferrari_model_family(key)):
        return paths.get((brand, family))
    return None


def _route_filters(filters: CarSearchFilters) -> CarSearchFilters:
    """Дополняет маршрут по подтверждённому индексу модельного года при отсутствии явного.

    :param filters: Условия поиска автомобиля.
    :returns: Условия подбора автомобиля.
    """
    filters = resolve_catalog_model(filters)
    if filters.generation or not filters.brand or not filters.model:
        return filters
    if entry := catalog_model_year(filters):
        labels = {label.strip().upper() for label in entry.generation_labels}
        generations = [
            generation
            for generation in model_generations(filters.brand, filters.model)
            if labels.intersection(generation.codes)
        ]
        if len(generations) == 1:
            return filters.with_generation(generations[0])
    return filters


def auto_ru_generation_paths(filters: CarSearchFilters) -> tuple[str, ...]:
    """Возвращает выпуски одного поколения от последнего рестайлинга к исходному.

    :param filters: Условия поиска автомобиля.
    :returns: Варианты для сопоставления.
    """
    filters = _route_filters(filters)
    generation = filters.generation
    if not generation:
        return ()
    model = filters.model
    if filters.brand == "Lexus" and model:
        model = lexus_model_family(model_comparison_key(filters.brand, model)) or model
    path = catalog_model_path(filters.brand, model, "auto_ru")
    if not path:
        return ()
    ids = generation.auto_ru_ids
    if filters.restyling == "any":
        ids = ids[1:]
    elif isinstance(filters.restyling, int):
        ids = ids[filters.restyling : filters.restyling + 1]
    return tuple(f"{path}/{identifier}" for identifier in reversed(ids))


def catalog_search_path(filters: CarSearchFilters, provider: Marketplace) -> str | None:
    """Выбирает проверенный маршрут семейства, поколения или модификации.

    :param filters: Условия поиска автомобиля.
    :param provider: Источник объявлений.
    :returns: Путь поиска в каталоге, если есть, иначе None.
    """
    filters = _route_filters(filters)
    if filters.generation:
        if provider == "auto_ru":
            paths = auto_ru_generation_paths(filters)
            if paths:
                return paths[0]
        else:
            path = catalog_model_path(
                filters.brand,
                filters.model,
                provider,
                modification=filters.modification,
            )
            if path:
                return f"{path}/generation{filters.generation.number}"
    if filters.generation_code and filters.brand == "Toyota" and filters.model == "Camry":
        return "toyota/camry"
    indexes = e_class_search_indexes(filters)
    if provider == "auto_ru" and len(indexes) == 1:
        if path := AUTO_RU_E_CLASS_INDEXES.get(indexes[0]):
            return path
    return catalog_model_path(
        filters.brand,
        filters.model,
        provider,
        modification=filters.modification,
    )


def _key(value: str) -> str:
    """Нормализует название марки или модели для сравнения.

    :param value: Исходное значение для проверки.
    :returns: Ключ записи.
    """
    return re.sub(r"[\s_-]+", "", value.casefold())


def find_model_route(
    html: str,
    *,
    brand: str,
    model: str,
    provider: str,
) -> str | None:
    """Ищет опубликованный площадкой маршрут модели в HTML.

    :param html: Исходная разметка страницы.
    :param brand: Марка автомобиля.
    :param model: Модель автомобиля.
    :param provider: Имя источника объявлений.
    :returns: Маршрут к модели, если есть, иначе None.
    """
    host = "auto.drom.ru" if provider == "drom" else "auto.ru"
    base = f"https://{host}/"
    wanted = _key(model)
    found = set()
    for link in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        parts = urlsplit(urljoin(base, str(link["href"])))
        if parts.scheme != "https" or parts.netloc != host:
            continue
        if provider == "drom":
            match = re.fullmatch(
                rf"/(?:[a-z0-9-]+/)?{re.escape(brand)}/([a-z0-9_~-]+)/",
                parts.path,
            )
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
