"""Conservative selection rules for automated leasing offers."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from app.domain.fuel import matches_fuel
from app.domain.generations import matches_generation, resolve_generation
from app.domain.location import matches_city
from app.domain.mercedes import (
    e_class_listing_index,
    e_class_search_indexes,
    s_class_long_confirmed,
)
from app.domain.model_alternatives import model_alternatives
from app.domain.photo_colors import base_body_colors
from app.domain.publication import RECENT_DAYS
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import (
    COLORS,
    Restyling,
    lexus_search_variant,
    matches_model_name,
    matches_transmission,
    model_comparison_key,
    normalize_taxonomy,
    restyling_from_label,
)
from app.domain.trim import trim_name
from app.domain.vehicle_request import (
    camry_generation,
    engine_volume,
    generation_labels,
    matches_model_year,
)
from app.providers.model_identity import (
    avito_escalade_v,
    catalog_listing_model,
    matches_land_cruiser_300,
)


class VatStatus(StrEnum):
    """Описывает достоверность сведений о НДС в цене."""

    INCLUDED = "included"
    EXCLUDED = "excluded"
    UNKNOWN = "unknown"


# Сохраняем позиции букв для дословной цитаты из описания продавца.
_VAT_LETTERS = str.maketrans("ёЁacekopxyABCEHKMOPTX", "еЕасекорхуАВСЕНКМОРТХ")
_PRICE = r"(?:цена|цены|стоимость)"
_INCLUDED_PRICE = re.compile(
    rf"\b{_PRICE}\s+(?:указан[аыо]?\s+)?с\s+(?:полным\s+)?ндс\b"
    rf"|\b{_PRICE}\s+(?:включает|включен|с\s+учетом)\s+(?:полного\s+)?ндс\b"
    r"|\bндс(?:\s+\d+(?:[,.]\d+)?\s*%)?\s+(?:уже\s+)?включен\s+в\s+"
    r"(?:указанную\s+)?(?:цену|стоимость|сумму)\b",
    re.IGNORECASE,
)
_EXCLUDED_PRICE = re.compile(
    rf"\b{_PRICE}\s+(?:указан[аыо]?\s+)?без\s+(?:учета\s+)?ндс\b"
    r"|\bндс\s+не\s+входит\s+в\s+(?:цену|стоимость)\b",
    re.IGNORECASE,
)
_QUALIFIED_VAT = re.compile(
    r"возмож|может|можно|при\s+услов|по\s+запрос|по\s+договоренност|"
    r"физ(?:ическ\w*|\.?)\s*лиц|юр(?:идическ\w*|\.?)\s*лиц|доплат|сверху|\+\s*\d|"
    r"ндс\s+и\s+без\b|(?:^|\s)не\s+(?:цена|цены|стоимость)",
    re.IGNORECASE,
)
_BUYER = r"(?:юр(?:идическ\w*|\.?)|физ(?:ическ\w*|\.?))\s*лиц"
_SERVICE_BUYER = re.compile(rf"\bтрейд[ -]ин\s+для\s+{_BUYER}\w*\b", re.IGNORECASE)
_CONDITIONAL_LISTED_PRICE = re.compile(
    rf"\b{_PRICE}[^.!?\n]{{0,100}}\b(?:сформирован[аы]?|действу\w*|актуальн\w*)"
    r"\s+(?:только\s+)?(?:при\s+(?!любом\b)|для\s+)",
    re.IGNORECASE,
)
_SALE_WITH_VAT = re.compile(
    r"(?:^[^\w\n]*|\|[ \t]*)в[ \t]+том[ \t]+числе[ \t]+ндс"
    r"(?:[ \t]+по[ \t]+ставке)?(?:[ \t]+\d+(?:[,.]\d+)?[ \t]*%)?[^\w\n]*$",
    re.IGNORECASE | re.MULTILINE,
)
_VAT_AMOUNT = re.compile(
    rf"\b{_PRICE}\s*[:–—-]?\s*(\d{{1,3}}(?:[ \u00a0\u202f]\d{{3}})+|\d{{6,}})"
    r"\s*(?:₽|руб(?:\.|лей|ля)?)?\s*[—–-]?\s*с\s+(?:полным\s+)?ндс\b"
    rf"|\b{_PRICE}\s+с\s+(?:полным\s+)?ндс\s*[:–—-]?\s*"
    r"(\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d{6,})"
    r"|\bндс(?:\s+\d+(?:[,.]\d+)?\s*%)?\s+(?:уже\s+)?включен\s+в\s+"
    r"(?:указанную\s+)?(?:цену|стоимость|сумму)\s*[:–—-]?\s*"
    r"(\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d{6,})",
    re.IGNORECASE,
)


def explicit_price_vat(source: str, *, has_sale_badge: bool = False) -> tuple[VatStatus, str]:
    """Распознаёт только прямые и не оговорённые утверждения о цене в объявлении."""
    text = source.translate(_VAT_LETTERS)
    found: list[tuple[VatStatus, re.Match[str]]] = []
    patterns = [
        (VatStatus.INCLUDED, _INCLUDED_PRICE),
        (VatStatus.EXCLUDED, _EXCLUDED_PRICE),
    ]
    if has_sale_badge:
        patterns.append((VatStatus.INCLUDED, _SALE_WITH_VAT))
    for status, pattern in patterns:
        for match in pattern.finditer(text):
            start = max((text.rfind(char, 0, match.start()) for char in ",;\n.!?"), default=-1) + 1
            ends = [text.find(char, match.end()) for char in ",;\n.!?"]
            end = min((pos for pos in ends if pos >= 0), default=len(text))
            clause = text[start:end]
            if pattern is _SALE_WITH_VAT:
                clause = f"{text[start : match.start()]} {text[match.end() : end]}"
            preceding = text[max(0, start - 60) : start]
            if _QUALIFIED_VAT.search(clause) or re.search(
                r"\b(?:возможно|вероятно|предположительно)\s*,\s*$",
                preceding,
                re.IGNORECASE,
            ):
                return VatStatus.UNKNOWN, ""
            found.append((status, match))
    if not found or len({status for status, _ in found}) != 1:
        return VatStatus.UNKNOWN, ""
    status, match = found[0]
    # Separate offers or added VAT make the price ambiguous even outside the matched clause.
    if re.search(
        r"\+\s*(?:\d|ндс)|\bплюс\s+(?:\d|ндс)|ндс\s+сверху|"
        r"доплат\w*[^.!?\n]{0,20}ндс|ндс[^.!?\n]{0,20}доплат",
        text,
        re.IGNORECASE,
    ):
        return VatStatus.UNKNOWN, ""
    buyer_terms = _SERVICE_BUYER.sub("", text)
    if re.search(rf"\bдля\s+{_BUYER}", buyer_terms, re.IGNORECASE):
        return VatStatus.UNKNOWN, ""
    if _CONDITIONAL_LISTED_PRICE.search(text):
        return VatStatus.UNKNOWN, ""
    if re.search(r"\bндс\s+не\s+(?:включен|учтен)\b", text, re.IGNORECASE):
        return VatStatus.UNKNOWN, ""
    if status == VatStatus.INCLUDED and re.search(r"\bбез\s+ндс\b", text, re.IGNORECASE):
        return VatStatus.UNKNOWN, ""
    if status == VatStatus.EXCLUDED and re.search(
        r"\bс\s+(?:полным\s+)?ндс\b", text, re.IGNORECASE
    ):
        return VatStatus.UNKNOWN, ""
    return status, source[match.start() : match.end()]


@dataclass(frozen=True)
class LeasingCandidate:
    """Содержит карточку, статус НДС и оценку совпадения."""

    listing: CarListing
    vat: VatStatus
    score: Decimal


SEARCH_RECENT_DAYS = 14
INITIAL_MILEAGE_KM = 1_000
NEW_CAR_MAX_MILEAGE_KM = 10_000
USED_CAR_MAX_MILEAGE_KM = 10_000
PREVIOUS_PRODUCTION_YEARS = 2
POPULAR_COLOR_PREMIUM_RUB = Decimal("20000")


def apply_mileage_default(filters: CarSearchFilters) -> CarSearchFilters:
    """Подставляет пробег по умолчанию с учётом требования нового автомобиля."""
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


def offer_search_attempts(filters: CarSearchFilters) -> Iterator[CarSearchFilters]:
    """Сначала ищет в городах заявки, затем повторяет подбор по России с исходных условий."""
    yield from _regional_attempts(filters)
    if filters.city:
        yield from _regional_attempts(filters.model_copy(update={"city": None}))


def _regional_attempts(filters: CarSearchFilters) -> Iterator[CarSearchFilters]:
    """Расширяет период и пробег, затем снимает пожелания до смены года выпуска."""
    maximum = filters.max_mileage_km
    if filters.vehicle_condition == "used":
        limit = maximum if maximum is not None else USED_CAR_MAX_MILEAGE_KM
        initial = limit
    else:
        limit = min(maximum, NEW_CAR_MAX_MILEAGE_KM) if maximum is not None else NEW_CAR_MAX_MILEAGE_KM
        initial = min(limit, INITIAL_MILEAGE_KM)
    days = filters.search_recent_days or SEARCH_RECENT_DAYS
    yield filters.model_copy(update={"max_mileage_km": initial, "search_recent_days": days})
    if not filters.brand or not filters.model:
        return
    extended = filters.model_copy(
        update={"max_mileage_km": limit, "search_recent_days": max(days, RECENT_DAYS)},
    )
    if initial != limit or days < RECENT_DAYS:
        yield extended

    if filters.color and filters.year_from is not None and filters.year_from > 1886:
        # Сначала проверяем тот же цвет у машин прошлого года, сохраняя пробег.
        previous_color = extended.model_copy(
            update={
                "year_from": filters.year_from - 1,
                "year_to": filters.year_from - 1,
                "max_mileage_km": initial,
            },
        ).with_catalog_engine(None)
        yield previous_color
        if initial != limit:
            yield previous_color.model_copy(update={"max_mileage_km": limit})

    alternative = extended.model_copy(
        update={
            "color": None,
            "preferred_body_colors": [],
            "interior_colors": [],
            "trim": None,
            "trim_level": None,
            "sort_by_price": True,
        },
    )
    if (
        filters.color
        or filters.preferred_body_colors
        or filters.interior_colors
        or filters.trim
        or filters.trim_level
    ):
        yield alternative

    # При одной верхней границе более ранние годы уже входили в исходную выдачу.
    if filters.year_from is not None and filters.year_from > 1886:
        previous = alternative.model_copy(
            update={
                "year_from": max(1886, filters.year_from - PREVIOUS_PRODUCTION_YEARS),
                "year_to": filters.year_from - 1,
            },
        )
    elif filters.model_year is not None and filters.model_year > 1886:
        previous = alternative.model_copy(update={"model_year": filters.model_year - 1})
    else:
        return
    # Справочные характеристики выпуска из заявки могут отсечь более ранние машины.
    previous = previous.with_catalog_engine(None)
    yield previous.model_copy(update={"max_mileage_km": initial})
    if initial != limit:
        yield previous


def listing_vat(listing: CarListing) -> VatStatus:
    """Подтверждает НДС только по явной формулировке о цене этого автомобиля."""
    text = f"{listing.title}\n{listing.description_original}"
    normalized = text.translate(_VAT_LETTERS)
    for match in _VAT_AMOUNT.finditer(normalized):
        value = next(group for group in match.groups() if group is not None)
        amount = Decimal(re.sub(r"\s", "", value))
        if amount != listing.price:
            return VatStatus.UNKNOWN
    attributes = listing.extra.get("attributes")
    label_excluded = False
    label_included = False
    if isinstance(attributes, dict):
        labels = " ".join(str(key) for key in attributes).casefold()
        label_excluded = bool(re.search(r"\bбез\s+ндс\b", labels))
        label_included = bool(re.search(r"\bпродажа\s+с\s+ндс\b", labels))
    if label_included and label_excluded:
        return VatStatus.UNKNOWN
    price_status, _ = explicit_price_vat(
        _VAT_AMOUNT.sub("Цена с НДС", normalized), has_sale_badge=label_included,
    )
    if price_status == VatStatus.INCLUDED:
        return VatStatus.UNKNOWN if label_excluded else price_status
    if price_status == VatStatus.EXCLUDED:
        return VatStatus.UNKNOWN if label_included else price_status
    # A qualifying or conflicting statement must not be overridden by a badge.
    if re.search(r"\bндс\b", text.translate(_VAT_LETTERS), re.IGNORECASE):
        return VatStatus.UNKNOWN
    if label_excluded:
        return VatStatus.EXCLUDED
    return VatStatus.UNKNOWN


def _bmw_x3_long_30l(listing: CarListing, requested: str) -> bool:
    """Распознаёт два публичных названия этой версии BMW X3 с подтверждением поколения."""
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
    """Сопоставляет Cayenne Coupe III с карточкой при подтверждении кузова и поколения."""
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


def matches_required_evidence(listing: CarListing, filters: CarSearchFilters) -> str | None:
    """Проверяет ограничения по цвету салона по данным объявления до проверки фотографий."""
    if filters.excluded_interior_colors:
        attributes = listing.extra.get("attributes")
        stated_colors = re.findall(
            r"^[^\w\n]*(?:(?:цвет[ \t]+салона|салон)[ \t]*:|"
            r"(?:двухцветный|комбинированный)[ \t]+(?:кожаный[ \t]+)?салон\b)"
            r"[ \t]*([^\n.!?;]+)",
            listing.description_original,
            flags=re.IGNORECASE | re.MULTILINE,
        )
        if isinstance(attributes, dict):
            stated_colors.extend(
                color
                for key in ("Цвет салона", "Цвет обивки", "Цвет интерьера")
                if isinstance(color := attributes.get(key), str)
            )
        actual = " ".join(stated_colors).casefold().replace("ё", "е")
        known = {
            name
            for name, variants in COLORS.items()
            if any(
                re.search(r"(?<!\w)" + re.escape(variant.replace("ё", "е")) + r"\w*", actual)
                for variant in variants
            )
        }
        excluded = {
            normalize_taxonomy("color", value) for value in filters.excluded_interior_colors
        }
        if not known:
            return "interior_color_unconfirmed"
        if known & excluded:
            return "interior_color_excluded"
    return None


def _matches_model(listing: CarListing, requested_model: str, modification: str | None) -> bool:
    """Сверяет модель, обозначения семейства и индекс модификации."""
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
    """Сверяет дизельный индекс Mercedes по заголовку с раздельной или слитной буквой d."""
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
    """Сверяет рестайлинг по названию карточки и данным о поколении."""
    labels = generation_labels(listing)
    stated = {value for label in labels if (value := restyling_from_label(label)) is not None}
    if wanted == "any":
        return bool(stated)
    return stated - {"any"} == {wanted}


def _model_rejections(listing: CarListing, filters: CarSearchFilters) -> Iterator[str]:
    """Проверяет модель, поколение, модификацию и комплектацию."""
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
    if modification and not indexes and not lexus_variant:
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
    if filters.trim:
        actual_trim = trim_name(listing)
        requested_trim = re.sub(r"[^\w]+", "", filters.trim.casefold().replace("ё", "е"))
        actual_trim = re.sub(r"[^\w]+", "", actual_trim.casefold().replace("ё", "е"))
        requested_trim = requested_trim.removeprefix("комплектация")
        actual_trim = actual_trim.removeprefix("комплектация")
        if not requested_trim or not actual_trim or requested_trim not in actual_trim:
            yield "trim"


def _specification_rejections(listing: CarListing, filters: CarSearchFilters) -> Iterator[str]:
    """Проверяет двигатель, коробку, привод, кузов и ограничения пробега."""
    if bounds := filters.nominal_displacement_bounds:
        volume = engine_volume(listing)
        if volume is None or not bounds[0] <= volume <= bounds[1]:
            yield "nominal_engine_volume_cm3"
    if filters.engine_volume_cm3 is not None:
        volume = engine_volume(listing)
        tolerance = 50 if filters.engine_volume_cm3 % 100 == 0 else 0
        if volume is None or volume < filters.engine_volume_cm3 - tolerance:
            yield "engine_volume_cm3"
        elif (
            filters.trim_level == "maximum"
            and volume > filters.engine_volume_cm3 + tolerance
            and not re.search(
                r"\b(?:от|не менее|минимум)\s*(?:\d(?:[.,]\d+)?\s*л\b|\d{3,5}\s*см)",
                filters.search_request,
                re.I,
            )
        ):
            yield "engine_volume_cm3"
    if not matches_fuel(listing, filters):
        yield "fuel_type"
    if filters.transmission and not matches_transmission(
        filters.transmission, listing.transmission
    ):
        yield "transmission"
    if filters.power_hp is not None and (
        listing.power_hp is None or listing.power_hp < filters.power_hp
    ):
        yield "power_hp"
    if (
        filters.color
        and not set(base_body_colors(listing.color)).intersection(base_body_colors(filters.color))
        and (listing.color is not None or not listing.photos)
    ):
        yield "color"
    if filters.drive:

        def normalize_drive(value: str) -> str:
            """Приводит название привода к общему значению."""
            value = value.casefold().strip().replace("ё", "е")
            aliases = {
                "полный": "full",
                "полный привод": "full",
                "4wd": "full",
                "awd": "full",
                "передний": "front",
                "передний привод": "front",
                "fwd": "front",
                "задний": "rear",
                "задний привод": "rear",
                "rwd": "rear",
            }
            return aliases.get(value, value)

        attrs = listing.extra.get("attributes")
        actual_drive = str(attrs.get("Привод", "")) if isinstance(attrs, dict) else ""
        if not actual_drive or normalize_drive(actual_drive) != normalize_drive(filters.drive):
            yield "drive"
    attrs = listing.extra.get("attributes")
    attrs = attrs if isinstance(attrs, dict) else {}
    if filters.body_type:
        actual = (
            str(attrs.get("Кузов") or attrs.get("Тип кузова") or "").casefold().replace("ё", "е")
        )
        wanted = filters.body_type.casefold().replace("ё", "е")
        if not actual or wanted not in actual:
            yield "body_type"
    if filters.steering_wheel:
        aliases = {"left": "лев", "левый": "лев", "right": "прав", "правый": "прав"}
        wanted = aliases.get(filters.steering_wheel.casefold(), filters.steering_wheel.casefold())
        actual = str(attrs.get("Руль", "")).casefold()
        if not actual or wanted not in actual:
            yield "steering_wheel"
    if (
        filters.max_mileage_km is not None
        and listing.mileage_km is not None
        and listing.mileage_km > filters.max_mileage_km
    ):
        yield "max_mileage_km"


def listing_rejections(listing: CarListing, filters: CarSearchFilters) -> Iterator[str]:
    """Выдаёт нарушенные критерии, позволяя остановиться при первом отказе."""
    if listing.demonstration or listing.currency != "RUB" or listing.price <= 0:
        if listing.demonstration:
            yield "demonstration=True"
        if listing.currency != "RUB":
            yield f"currency={listing.currency!r} (expected RUB)"
        if listing.price <= 0:
            yield f"price={listing.price} (must be positive)"
        return
    filters = resolve_generation(filters)
    yield from _model_rejections(listing, filters)
    if filters.city and not matches_city(listing.city, filters.city):
        yield "city"
    if filters.year_from is not None and (listing.year is None or listing.year < filters.year_from):
        yield "year_from"
    if filters.year_to is not None and (listing.year is None or listing.year > filters.year_to):
        yield "year_to"
    if not matches_model_year(listing, filters):
        yield "model_year"
    yield from _specification_rejections(listing, filters)


def score_listing(listing: CarListing, filters: CarSearchFilters) -> Decimal | None:
    """Возвращает баллы пожеланий только для подходящих автомобилей."""
    if next(listing_rejections(listing, filters), None) is not None:
        return None
    return preference_score(listing, filters)


def preference_score(listing: CarListing, filters: CarSearchFilters) -> Decimal:
    """Считает баллы пожеланий после проверки обязательных условий."""
    if not filters.preferences:
        return Decimal(0)
    score = Decimal(0)
    haystack = " ".join(
        [
            listing.description_original,
            listing.description_ru or "",
            *listing.equipment,
            listing.color or "",
        ]
    ).casefold()
    words = re.findall(r"[\w-]{3,}", filters.preferences.casefold())
    color_tokens = {variant.casefold() for variants in COLORS.values() for variant in variants}
    requested_colors = {
        color
        for color, variants in COLORS.items()
        if any(variant.casefold() in words for variant in variants)
    }
    if listing.color and listing.color.casefold() in requested_colors:
        score += 1
    for word in words:
        if (
            word not in color_tokens
            and word not in {"желательно", "предпочтительно", "цвет"}
            and word in haystack
        ):
            score += 1
    return score


def final_price(candidate: LeasingCandidate, vat_rate: Decimal, markup: Decimal) -> Decimal:
    """Прибавляет наценку в рублях и начисляет НДС на сумму, если он ещё не включён в цену."""
    if vat_rate < 0 or markup < 0 or not vat_rate.is_finite() or not markup.is_finite():
        raise ValueError("VAT rate and markup must be finite and non-negative")
    price = candidate.listing.price + markup
    if candidate.vat != VatStatus.INCLUDED:
        price *= 1 + vat_rate
    return price.quantize(Decimal("0.01"))


def use_default_color_priority(filters: CarSearchFilters) -> bool:
    """Решает, применять ли приоритет популярных цветов."""
    if filters.color or filters.sort_by_price:
        return False
    words = set(re.findall(r"[\w-]{3,}", filters.preferences.casefold()))
    russian_color = re.compile(
        r"^(?:ч[её]рн|бел|сер(?:ый|ого|ому|ым|ом|ая|ой|ую|ые|ых)|"
        r"серебрист|син|голуб|красн|зел[её]н|коричнев|бежев|ж[её]лт|оранжев)"
    )
    return not (
        any(russian_color.match(word) for word in words)
        or any(variant.casefold() in words for variants in COLORS.values() for variant in variants)
    )


def color_priority(listing: CarListing, enabled: bool) -> int:
    """Возвращает приоритет цвета для сортировки."""
    if not enabled:
        return 0
    color = normalize_taxonomy("color", listing.color)
    return {"black": 0, "white": 1, "grey": 2}.get(color or "", 3)


def select_candidate(
    candidates: list[LeasingCandidate],
    *,
    vat_rate: Decimal,
    markup: Decimal,
    prefer_default_colors: bool = False,
) -> LeasingCandidate | None:
    """Выбирает лучшую карточку с учётом цены и цвета."""
    eligible = [
        item for item in candidates if item.listing.currency == "RUB" and item.score.is_finite()
    ]
    if prefer_default_colors and eligible:
        cheapest = min(final_price(item, vat_rate, markup) for item in eligible)
        eligible = [
            item
            for item in eligible
            if final_price(item, vat_rate, markup) <= cheapest + POPULAR_COLOR_PREMIUM_RUB
        ]
    return min(
        eligible,
        key=lambda item: (
            color_priority(item.listing, prefer_default_colors),
            final_price(item, vat_rate, markup),
            -item.score,
            item.listing.source,
            item.listing.external_id,
        ),
        default=None,
    )
