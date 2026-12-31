"""Сопоставление топлива ДВС и гибридной силовой установки с заявкой."""

import re

from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import normalize_taxonomy

_EXCLUDE_HYBRIDS = re.compile(
    r"\b(?:без|кроме|исключая|исключить|не\s+(?:предлагать|рассматрива\w*|"
    r"нужен|нужны|хочу|хотим|интересу\w*))\s+"
    r"(?:(?:бензинов\w*|люб\w*|всяк\w*|каких-либо)\s+)?гибрид\w*\b"
    r"|\bне\s+гибрид(?:ы|ный|ная|ное|ную|ные)?\b"
    r"|\bгибрид\w*\s*[-—–:]?\s*(?:исключить|исключаем|нет|не\s+"
    r"(?:нуж\w*|подход\w*|предлага\w*|рассматрива\w*|интересу\w*|допуска\w*|хочу|хотим))\b"
    r"|(?<!не )\b(?:только|строго|исключительно|чистый)\s+бензин\w*\b(?!\s+гибрид)",
    re.IGNORECASE,
)
_PETROL = re.compile(r"\b(?:бензин\w*|petrol|gasoline|аи[\s-]?(?:80|92|95|98|100))\b", re.I)
_DIESEL = re.compile(r"\b(?:дизел\w*|diesel|дт)\b", re.I)


def requires_hybrid(text: str) -> bool:
    """Распознаёт обязательный гибрид отдельно от разрешений и альтернатив.

    :param text: Обрабатываемый текст.
    :returns: True, если обязателен гибрид.
    """
    if _EXCLUDE_HYBRIDS.search(" ".join(text.split())):
        return False
    for match in re.finditer(r"\b(?:гибрид(?:ный|ная|ное|ную)?|hybrid|phev|hev)\b", text, re.I):
        before, after = text[: match.start()], text[match.end():]
        if re.search(
            r"(?:\b(?:или|либо|можно|допустим\w*|желательно|предпочтительно|возможно|"
            r"включая|также|необязательно|в том числе|в\s*т\.?\s*ч\.?|не|без|кроме)|/)"
            r"\s*(?:и\s+)?(?:бензинов\w*\s+)?$"
            r"|\b(?:бензин|дизель)\s*[,/]\s*$",
            before,
            re.I,
        ) or re.match(
            r"\s*(?:/|или\b|либо\b|допустим\w*|можно|тоже\b|подойд\w*|необязател\w*|не\b|"
            r",\s*(?:бензин|дизель)\b)",
            after,
            re.I,
        ):
            continue
        return True
    return False


def allows_petrol_hybrids(filters: CarSearchFilters) -> bool:
    """Разрешает бензиновые гибриды, если клиент не ограничил поиск чистым бензином.

    :param filters: Условия поиска автомобиля.
    :returns: True, если допустим бензиновый гибрид.
    """
    return filters.fuel_type == "petrol" and not excludes_hybrids(filters)


def excludes_hybrids(filters: CarSearchFilters) -> bool:
    """Проверяет явный запрет гибридов в исходном тексте и пожеланиях.

    :param filters: Условия поиска автомобиля.
    :returns: True, если гибриды исключены.
    """
    return any(
        _EXCLUDE_HYBRIDS.search(" ".join(text.split()))
        for text in (filters.search_request, filters.preferences)
    )


def fuel_alternatives(fuel_type: str | None) -> tuple[str, ...]:
    """Возвращает допустимые типы топлива в порядке заявки.

    :param fuel_type: Тип топлива.
    :returns: Допустимые обозначения топлива.
    """
    return tuple(
        fuel
        for token in re.split(r"\s+(?:или|либо|or)\s+|\s*/\s*", fuel_type or "")
        if token and (fuel := normalize_taxonomy("fuel_type", token))
    )


def matches_fuel(
    listing: CarListing,
    filters: CarSearchFilters,
    *,
    allow_missing: bool = False,
) -> bool:
    """Допускает неизвестное топливо гибрида лишь до проверки подробной карточки.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :param allow_missing: Допускать ли отсутствие данных в краткой карточке.
    :returns: True, если тип топлива подходит.
    """
    fuels = fuel_alternatives(filters.fuel_type)
    if not fuels or listing.fuel_type in fuels:
        return True
    if listing.fuel_type is None:
        return allow_missing
    if listing.fuel_type != "hybrid" or excludes_hybrids(filters):
        return False
    petrol_hybrid = "petrol" in fuels
    diesel_hybrid = "diesel" in fuels and len(fuels) > 1
    if not (petrol_hybrid or diesel_hybrid):
        return False
    evidence = " ".join(
        value
        for section in ("attributes", "catalog_specs")
        if isinstance(fields := listing.extra.get(section), dict)
        for key in ("Двигатель", "Тип двигателя", "Марка топлива", "Тип топлива", "Топливо")
        if isinstance(value := fields.get(key), str)
    )
    if _DIESEL.search(evidence):
        return diesel_hybrid
    if _PETROL.search(evidence):
        return petrol_hybrid
    return allow_missing and not listing.extra.get("details_fetched_at")
