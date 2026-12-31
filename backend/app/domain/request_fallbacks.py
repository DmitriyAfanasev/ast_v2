"""Резервные правила для неполного разбора письма об автомобиле."""

import re
from decimal import Decimal

from app.domain.schemas import CarSearchFilters


def restore_listing_reference(filters: CarSearchFilters, new_limit_km: int) -> CarSearchFilters:
    """Уточняет состояние и литраж по совпадающим параметрам примера с Авито.

    :param filters: Условия поиска автомобиля.
    :param new_limit_km: Порог пробега нового автомобиля в км.
    :returns: Условия подбора автомобиля.
    """
    if not filters.brand or not filters.model:
        return filters
    name = re.escape(f"{filters.brand}_{filters.model}".replace(" ", "_"))
    links = re.finditer(
        rf"https?://(?:www\.|m\.)?avito\.ru/[^/\s]+/avtomobili/{name}_"
        r"(?P<litres>[1-9]\.\d)_(?:amt|at|mt|cvt)_\d{4}_"
        r"(?P<km>\d{1,6}(?:_\d{3})?)_km_\d+\b",
        filters.search_request,
        re.I,
    )
    examples = {(m["litres"], int(m["km"].replace("_", ""))) for m in links}
    if len(examples) != 1:
        return filters
    litres, mileage = examples.pop()
    result = filters.model_copy()
    if (
        result.vehicle_condition is None
        and result.max_mileage_km == mileage
        and mileage > new_limit_km
    ):
        result.vehicle_condition = "used"
    volume = int(Decimal(litres) * 1000)
    if (
        (result.modification or "").replace(",", ".") == litres
        and result.nominal_engine_volume_cm3 in (None, volume)
        and (
            result.engine_volume_cm3 is None
            or volume - 50 <= result.engine_volume_cm3 < volume + 50
        )
    ):
        result.modification = None
        result.nominal_engine_volume_cm3 = volume
    return result


def restore_request_color_and_year(
    filters: CarSearchFilters,
    current_year: int,
) -> CarSearchFilters:
    """Восстанавливает явный цвет кузова и год выпуска без обращения к внешним источникам.

    :param filters: Условия поиска автомобиля.
    :param current_year: Год на момент расчёта.
    :returns: Условия подбора автомобиля.
    """
    if not filters.color and not filters.preferred_body_colors:
        # Короткие письма вроде «Ищу белый лисян 7» иногда теряют цвет при разборе.
        request = filters.search_request.casefold()
        request = re.sub(
            r"\b(?:салон|интерьер)\s+(?:не\s+)?(?:бел\w*|ч[её]рн\w*)\b",
            "",
            request,
        )
        white = re.search(r"\bбел(?:ый|ую|ого)\b(?!\s+(?:салон|интерьер))", request)
        black = re.search(r"\bч[её]рн(?:ый|ую|ого)\b(?!\s+(?:салон|интерьер))", request)
        if bool(white) != bool(black):
            filters = filters.model_copy(update={"color": "white" if white else "black"})
    if (
        filters.year_from is None
        and filters.year_to is None
        and filters.model_year is None
        and filters.generation is None
    ):
        filters = filters.model_copy(update={"year_from": current_year})
    return filters
