"""Правила адаптации общего поискового запроса к площадкам."""

import re
from collections.abc import Callable

from app.domain.schemas import CarSearchFilters
from app.domain.taxonomy import lexus_search_variant
from app.providers.model_routes import catalog_model_path

type ProviderFilterRule = Callable[[CarSearchFilters, CarSearchFilters], CarSearchFilters]


def _drom_model(filters: CarSearchFilters, search: CarSearchFilters) -> CarSearchFilters:
    """Добавляет индекс модификации к краткому имени модели для Drom.

    :param filters: Условия поиска автомобиля.
    :param search: Условия поиска автомобиля.
    :returns: Условия подбора автомобиля.
    """
    model = (search.model or "").replace(" ", "")
    badge = re.match(r"^(\d{3})(?=\s|$)", filters.modification or "")
    if not (
        re.fullmatch(r"[a-zA-Z]{2,}", model)
        and badge
        and not catalog_model_path(filters.brand, search.model, "drom")
        and not (filters.brand == "Lexus" and lexus_search_variant(model, filters.modification))
    ):
        return search
    return search.model_copy(update={"model": model + badge[1]})


def _auto_ru_model(filters: CarSearchFilters, search: CarSearchFilters) -> CarSearchFilters:
    """Убирает индекс модификации из слитного имени модели для Auto.ru.

    :param filters: Условия поиска автомобиля.
    :param search: Условия поиска автомобиля.
    :returns: Условия подбора автомобиля.
    """
    model = (search.model or "").replace(" ", "")
    combined = re.fullmatch(r"([a-zA-Z]{2,})(\d{3})", model)
    if not (
        combined
        and filters.brand != "Lexus"
        and not catalog_model_path(filters.brand, search.model, "auto_ru")
    ):
        return search
    return search.model_copy(update={"model": combined[1]})


def _avito_price(filters: CarSearchFilters, search: CarSearchFilters) -> CarSearchFilters:
    """Передаёт рублёвые границы цены объявления в поиск Avito.

    :param filters: Условия поиска автомобиля.
    :param search: Условия поиска автомобиля.
    :returns: Условия подбора автомобиля.
    """
    if filters.currency != "RUB":
        return search
    return search.model_copy(
        update={
            "price_min": filters.price_min,
            "price_max": filters.price_max,
            "currency": filters.currency,
        },
    )


_PROVIDER_RULES: dict[str, ProviderFilterRule] = {
    "drom": _drom_model,
    "auto_ru": _auto_ru_model,
    "avito": _avito_price,
}


def provider_filters(
    name: str,
    filters: CarSearchFilters,
    search_filters: CarSearchFilters,
) -> CarSearchFilters:
    """Применяет общее ограничение года и правило выбранной площадки.

    :param name: Имя для поиска или отображения.
    :param filters: Условия поиска автомобиля.
    :param search_filters: Условия поиска автомобиля.
    :returns: Условия подбора автомобиля.
    """
    provider_filters = search_filters
    rule = _PROVIDER_RULES.get(name)
    if rule is not None:
        provider_filters = rule(filters, provider_filters)
    if filters.year_from is not None or filters.year_to is not None:
        provider_filters = provider_filters.model_copy(
            update={"year_from": filters.year_from, "year_to": filters.year_to},
        )
    return provider_filters
