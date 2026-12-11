"""Правила сопоставления Mercedes-Benz E‑Class и индексов E 300 / E 350."""

import re

from app.domain.schemas import CarListing, CarSearchFilters

E_CLASS = "E-Class"
_FAMILY = r"[eе][\s_-]*(?:class|klasse|klass|класс)"
_INDEX = r"(?:300|350)"
_EXPLICIT = re.compile(
    rf"(?<!\w)[eе][\s-]*({_INDEX})(?!\w)"
    rf"(?:\s*(?:или|or|/)\s*(?:[eе][\s-]*)?({_INDEX})(?!\w))?",
    re.IGNORECASE,
)
_LISTING_INDEX = re.compile(
    rf"(?<!\w)(?:{_FAMILY}(?:\s+[ivx]+\s*\([^)]*\))?\s+|[eе][\s-]*)"
    r"(\d{3})(?:[\s-]*(de|d|e|l|h))?(?!\w)",
    re.IGNORECASE,
)


def is_e_class(
    brand: str | None,
    model: str | None,
) -> bool:
    """Распознаёт название семейства Mercedes-Benz на обеих площадках."""
    return (brand or "").casefold() == "mercedes-benz" and bool(
        re.fullmatch(rf"(?:[eе]|{_FAMILY})", model or "", re.IGNORECASE),
    )


def e_class_search_indexes(
    filters: CarSearchFilters,
) -> tuple[str, ...]:
    """Читает допустимые индексы из нормализованных параметров поиска."""
    if not is_e_class(filters.brand, filters.model):
        return ()
    return _parse_indexes(filters.modification or "")


def _parse_indexes(
    value: str,
) -> tuple[str, ...]:
    """Распознаёт допустимые индексы без суффиксов двигателя и пакета оснащения."""
    indexes = []
    for part in re.split(r"\s*(?:\bили\b|\bor\b|/|,)\s*", value.strip(), flags=re.IGNORECASE):
        badge = re.fullmatch(rf"(?:[eе][\s-]*)?({_INDEX})", part, re.IGNORECASE)
        if badge is None:
            return ()
        indexes.append(badge[1])
    return tuple(dict.fromkeys(indexes))


def normalize_e_class_request(
    filters: CarSearchFilters,
    text: str,
) -> CarSearchFilters:
    """Разделяет семейство и индекс, сохраняя явные альтернативы из заявки."""
    if (filters.brand or "").casefold() != "mercedes-benz":
        return filters
    model = filters.model or ""
    model_index_text = re.sub(rf"^{_FAMILY}\s+(?=\d)", "E ", model, flags=re.IGNORECASE)
    model_indexes = _EXPLICIT.fullmatch(model_index_text)
    if not is_e_class(filters.brand, model) and model_indexes is None:
        return filters

    indexes = _parse_indexes(filters.modification or "")
    if filters.modification and not indexes:
        return filters
    if not indexes and model_indexes is not None:
        indexes = tuple(index for index in model_indexes.groups() if index)

    explicit = _EXPLICIT.search(text)
    if explicit and not re.search(r"\bне\s+$", text[:explicit.start()], re.IGNORECASE):
        stated = tuple(index for index in explicit.groups() if index)
        if not indexes or (len(stated) == 2 and set(indexes).intersection(stated)):
            indexes = stated
    if not indexes:
        return filters
    return filters.model_copy(update={
        "model": E_CLASS,
        "modification": " или ".join(f"E {index}" for index in dict.fromkeys(indexes)),
    })


def e_class_listing_index(
    listing: CarListing,
) -> str | None:
    """Извлекает подтверждённый индекс из названия карточки и комплектации."""
    if listing.brand.casefold() != "mercedes-benz" or not (
        is_e_class(listing.brand, listing.model)
        or _LISTING_INDEX.match(listing.model)
    ):
        return None
    attributes = listing.extra.get("attributes")
    trim = attributes.get("Комплектация") if isinstance(attributes, dict) else None
    structured = [listing.model, listing.title, listing.extra.get("equipment_display"), trim]
    matches = {
        match[1] + (match[2] or "").casefold()
        for label in structured
        if isinstance(label, str)
        for match in _LISTING_INDEX.finditer(label)
    }
    if not matches:
        for label in structured[2:]:
            if isinstance(label, str) and (badge := re.match(r"^(\d{3})(?=\s+\d[.,]\d)", label)):
                matches.add(badge[1])
    return next(iter(matches)) if len(matches) == 1 else None
