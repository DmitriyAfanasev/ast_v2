"""Локальные названия для текстового поиска и разбора объявлений Авито."""

import re

from app.catalog.avito_paths import AVITO_BRAND_PATHS, AVITO_MODEL_PATHS
from app.catalog.model_identity import (
    avito_escalade_v,
    catalog_listing_model,
    catalog_models,
    resolve_catalog_model,
)
from app.domain.errors import InvalidListing
from app.domain.generations import generation_search_label, split_generation
from app.domain.mercedes import e_class_search_indexes
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import lexus_search_variant, model_comparison_key


def _search_name(brand: str, model: str) -> str:
    """Приводит имена семейств к написанию для текстового запроса.

    :param brand: Марка автомобиля.
    :param model: Модель автомобиля.
    :returns: Название для поиска.
    """
    if brand == "BMW":
        return model.replace("-Series", " серия")
    if brand == "Mercedes-Benz":
        return model.replace("-Class", "-Класс")
    if brand == "Lexus":
        return re.sub(r"^([A-Z]{2})(?=\d{3})", r"\1 ", model)
    if brand == "Voyah" and model == "Free Plus":
        return "Free+"
    return model


# Ключи общие для площадок. Значения — названия для q, без чужих URL и ID выпусков.
AVITO_MODELS = {(brand, model): _search_name(brand, model) for brand, model in catalog_models()}
_BY_MODEL = {
    (brand, model_comparison_key(brand, model)): name
    for (brand, model), name in AVITO_MODELS.items()
}
_CATALOG_PATHS = {
    **{brand.casefold(): path for brand, path in AVITO_BRAND_PATHS.items()},
    **{f"{brand} {name}".casefold(): path for (brand, name), path in AVITO_MODEL_PATHS.items()},
}
_KNOWN_PATHS = frozenset(_CATALOG_PATHS.values())


def avito_catalog_path(query: str) -> str | None:
    """Возвращает только точный путь из каталога, не теряя уточнения текстового запроса.

    :param query: Параметры запроса.
    :returns: Путь каталога Авито, если есть, иначе None.
    """
    return _CATALOG_PATHS.get(query.casefold())


def is_avito_catalog_path(path: str) -> bool:
    """Проверяет путь марки или модели вместе с идентификатором площадки.

    :param path: Путь к ресурсу.
    :returns: True, если путь относится к каталогу Авито.
    """
    return path in _KNOWN_PATHS


def _model_name(filters: CarSearchFilters) -> str:
    """Учитывает отдельный индекс Lexus или Mercedes-Benz и сохраняет незнакомые модели.

    :param filters: Условия поиска автомобиля.
    :returns: Название модели.
    """
    brand, model = filters.brand, filters.model
    if not brand or not model:
        return model or ""
    indexes = e_class_search_indexes(filters)
    if len(indexes) == 1:
        return f"E {indexes[0]}"
    key = model_comparison_key(brand, model)
    if brand == "Lexus" and (variant := lexus_search_variant(model, filters.modification)):
        return _BY_MODEL.get((brand, variant), f"{model} {filters.modification}")
    return _BY_MODEL.get((brand, key), model)


def avito_search_text(filters: CarSearchFilters) -> str:
    """Строит запрос только из названия автомобиля и явно запрошенного выпуска.

    :param filters: Условия поиска автомобиля.
    :returns: Запрос для Авито.
    :raises InvalidListing: Для поиска Avito нужна марка или модель.
    """
    resolved = resolve_catalog_model(filters)
    identity = " ".join(part for part in (resolved.brand, _model_name(resolved)) if part)
    if not identity:
        raise InvalidListing("Для поиска Avito нужна марка или модель")
    if avito_escalade_v(resolved):
        identity = "Cadillac Escalade-V"
    elif generation := generation_search_label(resolved):
        identity += " " + generation
    if resolved.restyling:
        identity += " рестайлинг"
        if isinstance(resolved.restyling, int):
            identity += f" {resolved.restyling}"
    return identity


def avito_listing_model(listing: CarListing) -> str:
    """Уточняет семейство по заголовку, сохраняя исходные имена неизвестных моделей.

    :param listing: Карточка объявления.
    :returns: Модель в обозначениях Авито.
    """
    # В JSON-LD модель иногда служит единственным подтверждением кузова.
    if split_generation(listing.brand, listing.model)[1]:
        return listing.model
    return catalog_listing_model(listing)
