"""Ограничения пробега автомобиля."""

import re

from app.domain.schemas import CarSearchFilters

INITIAL_MILEAGE_KM = 1_000
NEW_CAR_MAX_MILEAGE_KM = 10_000
USED_CAR_MAX_MILEAGE_KM = 10_000


def explicit_mileage_limit(text: str) -> int | None:
    """Читает однозначный предел пробега в километрах из фрагмента одной машины.

    :param text: Обрабатываемый текст.
    :returns: Ограничение пробега в км, если есть, иначе None.
    """
    amount = r"(\d{1,3}(?:[ \u00a0\u202f]\d{3})?|\d{4,7})\s*(тыс(?:яч[аи]?)?|т)?\.?"
    limits = set()
    for pattern in (
        rf"\bпробег\w*\s*[:—-]?\s*до\s*{amount}(?:\s*км)?(?!\w)",
        rf"\bдо\s*{amount}\s*(?:км\s*)?пробег\w*\b",
    ):
        for match in re.finditer(pattern, text, re.I):
            number = int("".join(match[1].split()))
            limits.add(number * 1000 if match[2] else number)
    return limits.pop() if len(limits) == 1 else None


def apply_mileage_default(filters: CarSearchFilters) -> CarSearchFilters:
    """Подставляет пробег по умолчанию с учётом требования нового автомобиля.

    :param filters: Условия поиска автомобиля.
    :returns: Условия подбора автомобиля.
    """
    explicit = explicit_mileage_limit(filters.search_request)
    if explicit is not None:
        return filters.model_copy(update={"max_mileage_km": explicit})
    if (
        filters.max_mileage_km in (None, 0)
        and re.search(r"\bбез\s+пробега\b", filters.search_request, re.I)
        and not re.search(r"\b0\s*км\b", filters.search_request, re.I)
    ):
        return filters.model_copy(update={"max_mileage_km": INITIAL_MILEAGE_KM})
    if filters.max_mileage_km is not None:
        return filters
    if filters.vehicle_condition == "new":
        return filters.model_copy(update={"max_mileage_km": INITIAL_MILEAGE_KM})
    if filters.vehicle_condition == "used":
        return filters.model_copy(update={"max_mileage_km": USED_CAR_MAX_MILEAGE_KM})
    return filters.model_copy(update={"max_mileage_km": NEW_CAR_MAX_MILEAGE_KM})


def mileage_limits(filters: CarSearchFilters) -> tuple[int, int]:
    """Возвращает начальный и предельный пробег поиска в километрах.

    :param filters: Условия поиска автомобиля.
    :returns: Границы пробега в км.
    """
    maximum = filters.max_mileage_km
    if filters.vehicle_condition == "used" or (
        filters.vehicle_condition is None
        and maximum is not None
        and (
            maximum > NEW_CAR_MAX_MILEAGE_KM
            or explicit_mileage_limit(filters.search_request) is not None
        )
    ):
        limit = maximum if maximum is not None else USED_CAR_MAX_MILEAGE_KM
        initial = limit
    else:
        limit = (
            min(maximum, NEW_CAR_MAX_MILEAGE_KM) if maximum is not None else NEW_CAR_MAX_MILEAGE_KM
        )
        initial = min(limit, INITIAL_MILEAGE_KM)
    return initial, limit
