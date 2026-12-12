"""Сопоставление топлива ДВС и гибридной силовой установки с заявкой."""

import re

from app.domain.schemas import CarListing, CarSearchFilters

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
    """Распознаёт обязательный гибрид отдельно от разрешений и альтернатив."""
    if _EXCLUDE_HYBRIDS.search(" ".join(text.split())):
        return False
    for match in re.finditer(r"\b(?:гибрид(?:ный|ная|ное|ную)?|hybrid|phev|hev)\b", text, re.I):
        before, after = text[: match.start()], text[match.end() :]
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
    """Разрешает бензиновые гибриды, если клиент не ограничил поиск чистым бензином."""
    return filters.fuel_type == "petrol" and not any(
        _EXCLUDE_HYBRIDS.search(" ".join(text.split()))
        for text in (filters.search_request, filters.preferences)
    )


def matches_fuel(
    listing: CarListing,
    filters: CarSearchFilters,
    *,
    allow_missing: bool = False,
) -> bool:
    """Допускает неизвестное топливо гибрида лишь до проверки подробной карточки."""
    if not filters.fuel_type or listing.fuel_type == filters.fuel_type:
        return True
    if listing.fuel_type is None:
        return allow_missing
    if listing.fuel_type != "hybrid" or not allows_petrol_hybrids(filters):
        return False
    evidence = " ".join(
        value
        for section in ("attributes", "catalog_specs")
        if isinstance(fields := listing.extra.get(section), dict)
        for key in ("Двигатель", "Тип двигателя", "Марка топлива", "Тип топлива", "Топливо")
        if isinstance(value := fields.get(key), str)
    )
    if _DIESEL.search(evidence):
        return False
    return bool(_PETROL.search(evidence)) or (
        allow_missing and not listing.extra.get("details_fetched_at")
    )
