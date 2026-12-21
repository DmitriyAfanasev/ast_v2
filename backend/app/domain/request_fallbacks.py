"""Резервные правила для неполного разбора письма об автомобиле."""

import re

from app.domain.schemas import CarSearchFilters


def restore_request_color_and_year(
    filters: CarSearchFilters,
    current_year: int,
) -> CarSearchFilters:
    """Восстанавливает явный цвет кузова и год выпуска без обращения к внешним источникам."""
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
