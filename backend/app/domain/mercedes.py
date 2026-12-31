"""Правила сопоставления семейств, поколений и модификаций Mercedes-Benz."""

import re

from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import model_comparison_key

_S_FAMILY = r"(?:s|эс)(?:[ \t_‑–-]*(?:class|klasse|klass|класс))?"
_LONG = r"(?:long|лонг|lwb|(?:удлин[её]нная|длинная) база)"
_S_CODE = r"(?:w?22[123]|v223)"
_S_SUFFIX = (
    rf"(?:(?P<long>{_LONG})(?:\s+|$))?"
    rf"(?:\(?(?P<code>{_S_CODE})\)?)?"
    rf"(?:\s+(?P<after>{_LONG}))?"
)
_S_MODEL = re.compile(rf"{_S_FAMILY}(?:\s+{_S_SUFFIX})?", re.I)
_S_IN_TEXT = re.compile(
    rf"(?<!\w){_S_FAMILY}[ \t]+(?:(?P<long>{_LONG})[ \t]+)?"
    rf"\(?(?P<code>{_S_CODE})\)?(?:[ \t]+(?P<after>{_LONG}))?"
    r"(?!\w|\s*(?:л\.?\s*с\b|кВт\b|км\b))",
    re.I,
)
_SHORT_BASE = re.compile(rf"\b(?:не|без|not)\s+{_LONG}\b|\b(?:короткая база|short|swb)\b", re.I)
_LONG_TOKEN = re.compile(rf"(?<!\w){_LONG}(?!\w)", re.I)

E_CLASS = "E-Class"
G_CLASS_AMG = "G-Class AMG"
_FAMILY = r"[eе][\s_-]*(?:class|klasse|klass|класс)"
_AMG_TOKEN = re.compile(r"(?<!\w)(?:amg|амг)(?!\w)", re.IGNORECASE)
_AMG_PACKAGE = re.compile(
    r"(?<!\w)(?:amg|амг)[\s-]*(?:line|лайн|package|пакет|pack|оптик\w*|обвес\w*)"
    r"|(?<!\w)(?:line|лайн|package|пакет)[\s-]*(?:amg|амг)(?!\w)",
    re.IGNORECASE,
)
_AMG_BADGE = re.compile(r"(?<!\w)(?:[gг][\s-]*)?(?:53|55|63|65)(?!\w)", re.IGNORECASE)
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


def normalize_mercedes_request(filters: CarSearchFilters) -> CarSearchFilters:
    """Отделяет модификацию G-Класса и уточняет кузов и базу S-Класса.

    :param filters: Условия поиска автомобиля.
    :returns: Условия подбора автомобиля.
    """
    if filters.brand != "Mercedes-Benz" or not filters.model:
        return filters
    if not filters.modification and (
        badge := re.fullmatch(
            r"(?:[gг]|гелик)[ -]*(55|63|65)(?:[ -]*(amg|амг))?", filters.model, re.I
        )
    ):
        modification = f"G {badge[1]}" + (" AMG" if badge[2] else "")
        return filters.model_copy(update={"model": "G-Class", "modification": modification})
    return normalize_s_class_request(filters)


def normalize_s_class_request(filters: CarSearchFilters) -> CarSearchFilters:
    """Отделяет базу Long и индекс кузова S-Класса до поиска по каталогу.

    :param filters: Условия поиска автомобиля.
    :returns: Условия подбора автомобиля.
    """
    if filters.brand != "Mercedes-Benz" or not filters.model:
        return filters
    match = _S_MODEL.fullmatch(filters.model)
    if not match:
        return filters
    parts = [match]
    updates: dict[str, str | None] = {}
    for field in ("modification", "trim"):
        value = getattr(filters, field)
        if value and (suffix := re.fullmatch(_S_SUFFIX, value, re.I)):
            parts.append(suffix)
            updates[field] = None
    for mention in _S_IN_TEXT.finditer(filters.search_request):
        before = filters.search_request[max(0, mention.start() - 32) : mention.start()]
        if not re.search(r"\b(?:не|кроме|желательно|возможно)\s+$", before, re.I):
            parts.append(mention)
    codes = {part["code"].upper() for part in parts if part["code"]}
    codes = {"W" + code if code.isdigit() else code for code in codes}
    needs_long = any(part["long"] or part["after"] for part in parts)
    if len(codes) > 1 or not (codes or needs_long):
        return filters
    updates["model"] = "S-Class" + (" " + codes.pop() if codes else "")
    if needs_long:
        badge = updates.get("modification", filters.modification) or ""
        badge = _LONG_TOKEN.sub(" ", badge)
        updates["modification"] = " ".join((*badge.split(), "Long"))
    return filters.model_copy(update=updates)


def s_class_listing_family(model: str) -> str:
    """Отделяет Long от имени семейства, сохраняя исходные признаки в карточке.

    :param model: Модель автомобиля.
    :returns: Семейство модели S-класса.
    """
    match = _S_MODEL.fullmatch(model)
    if match and (match["long"] or match["after"] or match["code"]):
        return "S-Class"
    return model


def s_class_long_confirmed(listing: CarListing) -> bool:
    """Ищет длинную базу в названии и характеристиках самой машины.

    :param listing: Карточка объявления.
    :returns: True, если подтверждена длинная база S-класса.
    """
    labels = [listing.title, listing.model, listing.extra.get("equipment_display")]
    attributes = listing.extra.get("attributes")
    if isinstance(attributes, dict):
        labels.extend(attributes.get(key) for key in ("Модификация", "Комплектация", "Кузов"))
    text = "\n".join(label for label in labels if isinstance(label, str))
    return bool(_LONG_TOKEN.search(text) and not _SHORT_BASE.search(text))


def g_class_amg_model(model: str | None, modification: str | None) -> str | None:
    """Возвращает AMG-семейство G-Class для явной AMG-модификации.

    :param model: Модель автомобиля.
    :param modification: Модификация автомобиля.
    :returns: Модификация AMG, если есть, иначе None.
    """
    if not model or not modification:
        return None
    if model_comparison_key("Mercedes-Benz", model) != "g":
        return None
    cleaned = _AMG_PACKAGE.sub(" ", modification)
    if not (_AMG_TOKEN.search(cleaned) or _AMG_BADGE.search(cleaned)):
        return None
    return G_CLASS_AMG


def is_e_class(brand: str | None, model: str | None) -> bool:
    """Распознаёт название семейства Mercedes-Benz на обеих площадках.

    :param brand: Марка автомобиля.
    :param model: Модель автомобиля.
    :returns: True, если модель относится к E-классу.
    """
    return (brand or "").casefold() == "mercedes-benz" and bool(
        re.fullmatch(rf"(?:[eе]|{_FAMILY})", model or "", re.IGNORECASE),
    )


def e_class_search_indexes(filters: CarSearchFilters) -> tuple[str, ...]:
    """Читает допустимые индексы из нормализованных параметров поиска.

    :param filters: Условия поиска автомобиля.
    :returns: Варианты для сопоставления.
    """
    if not is_e_class(filters.brand, filters.model):
        return ()
    return _parse_indexes(filters.modification or "")


def _parse_indexes(value: str) -> tuple[str, ...]:
    """Распознаёт допустимые индексы без суффиксов двигателя и пакета оснащения.

    :param value: Исходное значение для проверки.
    :returns: Варианты для сопоставления.
    """
    indexes = []
    for part in re.split(r"\s*(?:\bили\b|\bor\b|/|,)\s*", value.strip(), flags=re.IGNORECASE):
        badge = re.fullmatch(rf"(?:[eе][\s-]*)?({_INDEX})", part, re.IGNORECASE)
        if badge is None:
            return ()
        indexes.append(badge[1])
    return tuple(dict.fromkeys(indexes))


def normalize_e_class_request(filters: CarSearchFilters, text: str) -> CarSearchFilters:
    """Разделяет семейство и индекс, сохраняя явные альтернативы из заявки.

    :param filters: Условия поиска автомобиля.
    :param text: Обрабатываемый текст.
    :returns: Условия подбора автомобиля.
    """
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
    if explicit and not re.search(r"\bне\s+$", text[: explicit.start()], re.IGNORECASE):
        stated = tuple(index for index in explicit.groups() if index)
        if not indexes or (len(stated) == 2 and set(indexes).intersection(stated)):
            indexes = stated
    if not indexes:
        return filters
    return filters.model_copy(
        update={
            "model": E_CLASS,
            "modification": " или ".join(f"E {index}" for index in dict.fromkeys(indexes)),
        }
    )


def e_class_listing_index(listing: CarListing) -> str | None:
    """Извлекает подтверждённый индекс из названия карточки и комплектации.

    :param listing: Карточка объявления.
    :returns: Индекс E-класса, если есть, иначе None.
    """
    if listing.brand.casefold() != "mercedes-benz" or not (
        is_e_class(listing.brand, listing.model) or _LISTING_INDEX.match(listing.model)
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
