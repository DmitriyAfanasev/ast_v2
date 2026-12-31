"""Последовательность расширения условий поиска."""

from collections.abc import Iterator

from app.domain.location import includes_central_district
from app.domain.publication import RECENT_DAYS
from app.domain.schemas import CarSearchFilters
from app.offers.search.mileage import mileage_limits

PREVIOUS_PRODUCTION_YEARS = 2


def offer_search_attempts(filters: CarSearchFilters) -> Iterator[CarSearchFilters]:
    """Расширяет поиск по городам до России, сохраняя явно указанный федеральный округ.

    :param filters: Условия поиска автомобиля.
    :yields: Условия очередной попытки подбора.
    """
    yield from _regional_attempts(filters)
    if filters.city and not includes_central_district(filters.city):
        yield from _regional_attempts(filters.model_copy(update={"city": None}))


def _regional_attempts(filters: CarSearchFilters) -> Iterator[CarSearchFilters]:
    """Расширяет пробег, затем снимает пожелания до смены года выпуска.

    :param filters: Условия поиска автомобиля.
    :yields: Условия очередной попытки подбора.
    """
    initial, limit = mileage_limits(filters)
    yield filters.model_copy(update={"max_mileage_km": initial, "search_recent_days": RECENT_DAYS})
    if not filters.brand or not filters.model:
        return
    extended = filters.model_copy(
        update={"max_mileage_km": limit, "search_recent_days": RECENT_DAYS},
    )
    if initial != limit:
        yield extended

    yield from _previous_color(extended, initial, limit)
    alternative = _without_preferences(extended)
    if (
        filters.color
        or filters.preferred_body_colors
        or filters.interior_colors
        or filters.trim
        or filters.trim_level
    ):
        yield alternative

    yield from _previous_years(alternative, initial, limit)


def _previous_color(
    filters: CarSearchFilters,
    initial: int,
    limit: int,
) -> Iterator[CarSearchFilters]:
    """Проверяет прошлый год с исходным цветом до снятия пожеланий.

    :param filters: Условия поиска автомобиля.
    :param initial: Начальное значение.
    :param limit: Максимальное число элементов.
    :yields: Условия очередной попытки подбора.
    """
    if filters.color and filters.year_from is not None and filters.year_from > 1886:
        # Сначала проверяем тот же цвет у машин прошлого года, сохраняя пробег.
        previous_color = filters.model_copy(
            update={
                "year_from": filters.year_from - 1,
                "year_to": filters.year_from - 1,
                "max_mileage_km": initial,
            },
        ).with_catalog_engine(None)
        yield previous_color
        if initial != limit:
            yield previous_color.model_copy(update={"max_mileage_km": limit})


def _without_preferences(filters: CarSearchFilters) -> CarSearchFilters:
    """Снимает пожелания по цветам и комплектации, сохраняя обязательные условия.

    :param filters: Условия поиска автомобиля.
    :returns: Условия подбора автомобиля.
    """
    return filters.model_copy(
        update={
            "color": None,
            "preferred_body_colors": [],
            "interior_colors": [],
            "trim": None,
            "trim_level": None,
            "sort_by_price": True,
        },
    )


def _previous_years(
    filters: CarSearchFilters,
    initial: int,
    limit: int,
) -> Iterator[CarSearchFilters]:
    """Переходит к более ранним годам без характеристик двигателя исходного выпуска.

    :param filters: Условия поиска автомобиля.
    :param initial: Начальное значение.
    :param limit: Максимальное число элементов.
    :yields: Условия очередной попытки подбора.
    """
    # При одной верхней границе более ранние годы уже входили в исходную выдачу.
    if filters.year_from is not None and filters.year_from > 1886:
        previous = filters.model_copy(
            update={
                "year_from": max(1886, filters.year_from - PREVIOUS_PRODUCTION_YEARS),
                "year_to": filters.year_from - 1,
            },
        )
    elif filters.model_year is not None and filters.model_year > 1886:
        previous = filters.model_copy(update={"model_year": filters.model_year - 1})
    else:
        return
    # Справочные характеристики выпуска из заявки могут отсечь более ранние машины.
    previous = previous.with_catalog_engine(None)
    yield previous.model_copy(update={"max_mileage_km": initial})
    if initial != limit:
        yield previous
