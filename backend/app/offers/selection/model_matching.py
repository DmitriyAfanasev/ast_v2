"""Сопоставление модели, поколения и модификации."""

import re
from collections.abc import Iterator

from app.catalog.model_identity import (
    avito_escalade_v,
    catalog_listing_model,
    matches_land_cruiser_300,
)
from app.domain.generations import matches_generation
from app.domain.mercedes import (
    e_class_listing_index,
    e_class_search_indexes,
    s_class_long_confirmed,
)
from app.domain.model_alternatives import model_alternatives
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import (
    Restyling,
    lexus_search_variant,
    matches_model_name,
    model_comparison_key,
    restyling_from_label,
)
from app.domain.trim import matches_requested_trim
from app.domain.vehicle_request import (
    camry_generation,
    generation_labels,
)


def _bmw_x3_long_30l(listing: CarListing, requested: str) -> bool:
    """Распознаёт два публичных названия этой версии BMW X3 с подтверждением поколения.

    :param listing: Карточка объявления.
    :param requested: Требование из заявки.
    :returns: True, если найден удлинённый BMW X3 с двигателем 3 л.
    """
    if listing.brand.casefold() != "bmw" or listing.model.casefold() != "x3":
        return False
    if not re.fullmatch(r"\s*long\s+30l\s+xdrive\s+iv\s*", requested, re.IGNORECASE):
        return False
    equipment = str(listing.extra.get("equipment_display") or "")
    if not re.search(r"(?<!\w)xdrive\s*30li(?!\w)", equipment, re.IGNORECASE):
        return False
    attributes = listing.extra.get("attributes")
    if not isinstance(attributes, dict):
        return False
    return bool(
        re.search(r"(?<!\d)4\s+поколение\b", str(attributes.get("Поколение", "")), re.IGNORECASE)
    )


def _cayenne_coupe_match(listing: CarListing, requested: str) -> bool:
    """Сопоставляет Cayenne Coupe III с карточкой при подтверждении кузова и поколения.

    :param listing: Карточка объявления.
    :param requested: Требование из заявки.
    :returns: True, если подходит модификация Cayenne Coupe.
    """
    if listing.brand.casefold() != "porsche" or not re.fullmatch(
        r"cayenne\s+coup[eé]\s+iii",
        requested,
        re.IGNORECASE,
    ):
        return False
    if not re.fullmatch(r"cayenne(?:[\s_-]+coup[eé])?", listing.model, re.IGNORECASE):
        return False
    attrs = listing.extra.get("attributes")
    if (
        listing.source == "drom"
        and re.fullmatch(r"cayenne[\s_-]+coup[eé]", listing.model, re.IGNORECASE)
        and isinstance(attrs, dict)
        and re.fullmatch(
            r"1\s+поколение(?:\s*,\s*рестайлинг)?",
            str(attrs.get("Поколение", "")).strip(),
            re.IGNORECASE,
        )
    ):
        # Дром нумерует Coupé отдельно от базового Cayenne (кузов E3).
        return True
    facts = f"{listing.model} {listing.title} {attrs if isinstance(attrs, dict) else ''}"
    return bool(
        re.search(r"\b(?:coupe|coupé|купе)\b", facts, re.IGNORECASE)
        and re.search(r"\b(?:iii|3\s*поколени\w*)\b", facts, re.IGNORECASE)
    )


def _matches_model(listing: CarListing, requested_model: str, modification: str | None) -> bool:
    """Сверяет модель, обозначения семейства и индекс модификации.

    :param listing: Карточка объявления.
    :param requested_model: Модель из запроса.
    :param modification: Модификация автомобиля.
    :returns: True, если модель соответствует запросу.
    """
    series = matches_land_cruiser_300(listing, requested_model)
    if series is not None:
        return series
    model = catalog_listing_model(listing)
    if matches_model_name(listing.brand, requested_model, model, listing.title):
        return True
    if listing.brand == "Ferrari":
        return False
    requested = model_comparison_key(listing.brand, requested_model)
    actual = model_comparison_key(listing.brand, model)
    badge_match = re.match(r"^(\d{3})(?=\s|$)", modification or "")
    requested_full = (
        requested + badge_match[1]
        if badge_match and re.fullmatch(r"[a-z]{2,}", requested)
        else requested
    )
    return bool(
        requested_full == actual
        or (
            re.fullmatch(r"[a-z]{2,}\d{3}", requested_full)
            and requested_full[:-3] == actual
            and re.search(
                r"(?<!\w)" + re.escape(actual) + r"[\s-]*" + requested_full[-3:] + r"(?!\w)",
                listing.title,
                re.IGNORECASE,
            )
        )
        or _cayenne_coupe_match(listing, requested_model)
    )


def matches_mercedes_diesel(listing: CarListing, filters: CarSearchFilters) -> bool:
    """Сверяет дизельный индекс Mercedes по заголовку с раздельной или слитной буквой d.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :returns: True, если совпадает дизельная версия Mercedes.
    """
    if listing.brand != "Mercedes-Benz" or filters.brand != listing.brand:
        return False
    family = model_comparison_key(filters.brand, filters.model or "")
    if family not in {"g", "gle"}:
        return False
    badge = re.fullmatch(rf"(?:{family}[\s-]*)?(\d{{3}})\s*d", filters.modification or "", re.I)
    if not badge:
        return False
    pattern = rf"(?<!\w)(?:{family}[\s-]*)?{badge[1]}\s*d(?!\w)"
    return re.search(pattern, listing.title, re.I) is not None


def _matches_restyling(listing: CarListing, wanted: Restyling) -> bool:
    """Сверяет рестайлинг по названию карточки и данным о поколении.

    :param listing: Карточка объявления.
    :param wanted: Требуемое значение.
    :returns: True, если рестайлинг соответствует запросу.
    """
    labels = generation_labels(listing)
    stated = {value for label in labels if (value := restyling_from_label(label)) is not None}
    if wanted == "any":
        return bool(stated)
    return stated - {"any"} == {wanted}


def model_rejections(listing: CarListing, filters: CarSearchFilters) -> Iterator[str]:
    """Проверяет модель, поколение, модификацию и комплектацию.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :yields: Причины отклонения объявления.
    """
    if not matches_generation(listing, filters):
        yield "generation_code"
    if filters.vehicle_condition == "used" and not (
        listing.extra.get("vehicle_condition") == "used"
        or (
            listing.extra.get("vehicle_condition") != "new"
            and listing.mileage_km is not None
            and listing.mileage_km > 0
        )
    ):
        yield "vehicle_condition"
    if filters.brand and listing.brand.casefold() != filters.brand.casefold():
        yield "brand"
    indexes = e_class_search_indexes(filters)
    lexus_variant = (
        lexus_search_variant(filters.model, filters.modification)
        if filters.brand == "Lexus" and filters.model
        else None
    )
    if indexes:
        if e_class_listing_index(listing) not in indexes:
            yield "model"
    elif (
        filters.model
        and not any(
            _matches_model(listing, model, filters.modification)
            for model in model_alternatives(
                "Escalade-V"
                if listing.source in {"avito", "avtonika"} and avito_escalade_v(filters)
                else lexus_variant or filters.model
            )
        )
        and not (filters.generation_code and camry_generation(listing) == filters.generation_code)
    ):
        yield "model"
    if filters.generation_code and camry_generation(listing) != filters.generation_code:
        yield "generation_code"
    if filters.restyling is not None and not _matches_restyling(listing, filters.restyling):
        yield "restyling"
    yield from _modification_rejections(listing, filters, bool(indexes or lexus_variant))
    if filters.trim and not matches_requested_trim(listing, filters):
        yield "trim"


def _modification_rejections(
    listing: CarListing,
    filters: CarSearchFilters,
    matched_by_model: bool,
) -> Iterator[str]:
    """Проверяет длину базы и обозначение версии, если его не подтверждает модель.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :param matched_by_model: Совпала ли модель.
    :yields: Причины отклонения объявления.
    """
    modification = filters.modification
    if (
        modification
        and listing.brand == "Mercedes-Benz"
        and model_comparison_key(listing.brand, catalog_listing_model(listing)) == "s"
        and re.search(r"\bLong\b", modification, re.I)
    ):
        if not s_class_long_confirmed(listing):
            yield "modification"
        modification = re.sub(r"\bLong\b", "", modification, flags=re.I).strip()
    if modification and not matched_by_model:
        badge = re.escape(modification.casefold())
        text = (
            f"{listing.title} {listing.model} {listing.description_original} "
            f"{listing.extra.get('equipment_display', '')}"
        ).casefold()
        text = re.sub(r"\b([a-z]{2,})(\d{3})\b", r"\1 \2", text)
        structured = (
            f"{listing.title} {listing.model} {listing.extra.get('equipment_display', '')}"
        ).casefold()
        structured = re.sub(r"\b([a-z]{2,})(\d{3})\b", r"\1 \2", structured)
        if listing.brand == "Mercedes-Benz":
            structured = re.sub(r"\b[gг][ -]?(55|63|65)\b", r"g \1", structured)
        parts = modification.casefold().split()
        split_match = len(parts) > 1 and all(
            re.search(r"(?<!\w)" + re.escape(part) + r"(?!\w)", structured) for part in parts
        )
        if (
            not re.search(r"(?<!\w)" + badge + r"(?!\w)", text)
            and not split_match
            and not matches_mercedes_diesel(listing, filters)
            and not _bmw_x3_long_30l(listing, modification)
        ):
            yield "modification"
