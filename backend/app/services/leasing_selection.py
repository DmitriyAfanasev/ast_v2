"""Conservative selection rules for automated leasing offers."""

import re
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import COLORS, color_alternatives, matches_transmission, normalize_taxonomy


class VatStatus(StrEnum):
    """Описывает достоверность сведений о НДС в цене."""

    INCLUDED = "included"
    EXCLUDED = "excluded"
    UNKNOWN = "unknown"


_PRICE = r"(?:цена|цены|стоимость)"
_INCLUDED_PRICE = re.compile(
    rf"\b{_PRICE}\s+(?:указан[аыо]?\s+)?с\s+(?:полным\s+)?ндс\b"
    rf"|\b{_PRICE}\s+(?:включает|включен|с\s+учетом)\s+(?:полного\s+)?ндс\b"
    r"|\bндс\s+включен\s+в\s+(?:цену|стоимость)\b",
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
    r"(?:^|\s)не\s+(?:цена|цены|стоимость)",
    re.IGNORECASE,
)


def explicit_price_vat(source: str) -> tuple[VatStatus, str]:
    """Распознаёт только прямые и не оговорённые утверждения о цене в объявлении."""
    text = source.replace("ё", "е").replace("Ё", "Е")
    found: list[tuple[VatStatus, re.Match[str]]] = []
    for status, pattern in (
        (VatStatus.INCLUDED, _INCLUDED_PRICE),
        (VatStatus.EXCLUDED, _EXCLUDED_PRICE),
    ):
        for match in pattern.finditer(text):
            start = max((text.rfind(char, 0, match.start()) for char in ",;\n.!?"), default=-1) + 1
            ends = [text.find(char, match.end()) for char in ",;\n.!?"]
            end = min((pos for pos in ends if pos >= 0), default=len(text))
            if _QUALIFIED_VAT.search(text[start:end]):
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
    if re.search(
        r"\b(?:только\s+)?для\s+(?:юр(?:идическ\w*|\.?)|физ(?:ическ\w*|\.?))\s*лиц",
        text,
        re.IGNORECASE,
    ):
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


def apply_mileage_default(filters: CarSearchFilters) -> CarSearchFilters:
    """Подставляет ограничение пробега для новых автомобилей."""
    if filters.max_mileage_km is not None:
        return filters
    return filters.model_copy(update={"max_mileage_km": 10_000})


NEW_CAR_MAX_MILEAGE_KM = 10_000
POPULAR_COLOR_PREMIUM_RUB = Decimal("20000")


def apply_new_car_mileage_limit(filters: CarSearchFilters) -> CarSearchFilters:
    """Ограничивает поиск новых автомобилей разумным пробегом."""
    if filters.vehicle_condition != "new":
        return filters
    maximum = (
        min(filters.max_mileage_km, NEW_CAR_MAX_MILEAGE_KM)
        if filters.max_mileage_km is not None
        else NEW_CAR_MAX_MILEAGE_KM
    )
    return filters.model_copy(update={"max_mileage_km": maximum})


def listing_vat(listing: CarListing) -> VatStatus:
    """Берёт явную формулировку цены или непротиворечивую метку площадки о НДС."""
    text = f"{listing.title}\n{listing.description_original}"
    price_status, _ = explicit_price_vat(text)
    attributes = listing.extra.get("attributes")
    label_excluded = False
    label_included = False
    if isinstance(attributes, dict):
        labels = " ".join(str(key) for key in attributes).casefold()
        label_excluded = bool(re.search(r"\bбез\s+ндс\b", labels))
        label_included = bool(re.search(r"\bпродажа\s+с\s+ндс\b", labels))
    if label_included and label_excluded:
        return VatStatus.UNKNOWN
    if price_status == VatStatus.INCLUDED:
        return VatStatus.UNKNOWN if label_excluded else price_status
    if price_status == VatStatus.EXCLUDED:
        return VatStatus.UNKNOWN if label_included else price_status
    # A qualifying or conflicting statement must not be overridden by a badge.
    if re.search(r"\bндс\b", text, re.IGNORECASE):
        return VatStatus.UNKNOWN
    if label_included:
        return VatStatus.INCLUDED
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


def score_listing(listing: CarListing, filters: CarSearchFilters) -> Decimal | None:
    """Проверяет пригодные факты и обязательные ограничения запроса перед оценкой пожеланий."""
    if listing.demonstration or listing.currency != "RUB" or listing.price <= 0:
        return None
    if (
        filters.vehicle_condition
        and filters.vehicle_condition != "new"
        and listing.extra.get("vehicle_condition") != filters.vehicle_condition
    ):
        return None
    for field in ("brand", "model"):
        wanted = getattr(filters, field)
        if wanted and getattr(listing, field).casefold() != wanted.casefold():
            requested = re.sub(r"[\s_-]+", "", wanted.casefold())
            actual = re.sub(r"[\s_-]+", "", listing.model.casefold())
            badge_match = re.match(r"^(\d{3})(?=\s|$)", filters.modification or "")
            requested_full = (
                requested + badge_match[1]
                if badge_match and re.fullmatch(r"[a-z]{2,}", requested)
                else requested
            )
            same_combined = field == "model" and requested_full == actual
            actual_family = (
                field == "model"
                and re.fullmatch(r"[a-z]{2,}\d{3}", requested_full)
                and re.sub(r"\d{3}$", "", requested_full) == actual
                and re.search(
                    r"(?<!\w)" + re.escape(actual) + r"[\s-]*" + requested_full[-3:] + r"(?!\w)",
                    listing.title,
                    re.I,
                )
            )
            if not (same_combined or actual_family):
                return None
    if filters.modification:
        badge = re.escape(filters.modification.casefold())
        text = (
            f"{listing.title} {listing.model} {listing.description_original} "
            f"{listing.extra.get('equipment_display', '')}"
        ).casefold()
        text = re.sub(r"\b([a-z]{2,})(\d{3})\b", r"\1 \2", text)
        structured = (
            f"{listing.title} {listing.model} {listing.extra.get('equipment_display', '')}"
        ).casefold()
        structured = re.sub(r"\b([a-z]{2,})(\d{3})\b", r"\1 \2", structured)
        parts = filters.modification.casefold().split()
        split_match = len(parts) > 1 and all(
            re.search(r"(?<!\w)" + re.escape(part) + r"(?!\w)", structured) for part in parts
        )
        if (
            not re.search(r"(?<!\w)" + badge + r"(?!\w)", text)
            and not split_match
            and not _bmw_x3_long_30l(listing, filters.modification)
        ):
            return None
    if filters.trim:
        attributes = listing.extra.get("attributes")
        actual_trim = (
            str(attributes.get("Комплектация", "")) if isinstance(attributes, dict) else ""
        )
        actual_trim = actual_trim or str(listing.extra.get("equipment_display", ""))
        requested_trim = re.sub(r"[^\w]+", "", filters.trim.casefold().replace("ё", "е"))
        actual_trim = re.sub(r"[^\w]+", "", actual_trim.casefold().replace("ё", "е"))
        requested_trim = requested_trim.removeprefix("комплектация")
        actual_trim = actual_trim.removeprefix("комплектация")
        if not requested_trim or not actual_trim or requested_trim not in actual_trim:
            return None
    if filters.city and (not listing.city or listing.city.casefold() != filters.city.casefold()):
        return None
    if filters.year_from is not None and (listing.year is None or listing.year < filters.year_from):
        return None
    if filters.year_to is not None and (listing.year is None or listing.year > filters.year_to):
        return None
    if filters.engine_volume_cm3 is not None:
        volume = listing.engine_volume_cm3
        if volume is None:
            display = str(listing.extra.get("engine_volume_display", ""))
            match = re.fullmatch(r"(\d+[.,]\d+)\s*л", display)
            if match:
                volume = int(Decimal(match[1].replace(",", ".")) * 1000)
        if volume is None or volume < filters.engine_volume_cm3:
            return None
    for field in ("fuel_type",):
        wanted = getattr(filters, field)
        if wanted and str(getattr(listing, field)).casefold() != str(wanted).casefold():
            return None
    if filters.transmission and not matches_transmission(filters.transmission, listing.transmission):
        return None
    if filters.power_hp is not None and (
        listing.power_hp is None or listing.power_hp < filters.power_hp
    ):
        return None
    if filters.color and listing.color not in color_alternatives(filters.color):
        return None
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
            return None
    attrs = listing.extra.get("attributes")
    attrs = attrs if isinstance(attrs, dict) else {}
    if filters.body_type:
        actual = (
            str(attrs.get("Кузов") or attrs.get("Тип кузова") or "").casefold().replace("ё", "е")
        )
        wanted = filters.body_type.casefold().replace("ё", "е")
        if not actual or wanted not in actual:
            return None
    if filters.steering_wheel:
        aliases = {"left": "лев", "левый": "лев", "right": "прав", "правый": "прав"}
        wanted = aliases.get(filters.steering_wheel.casefold(), filters.steering_wheel.casefold())
        actual = str(attrs.get("Руль", "")).casefold()
        if not actual or wanted not in actual:
            return None
    if (
        filters.max_mileage_km is not None
        and listing.mileage_km is not None
        and listing.mileage_km > filters.max_mileage_km
    ):
        return None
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
    """Считает итоговую цену с НДС и наценкой."""
    if vat_rate < 0 or markup < 0 or not vat_rate.is_finite() or not markup.is_finite():
        raise ValueError("VAT rate and markup must be finite and non-negative")
    price = candidate.listing.price
    if candidate.vat == VatStatus.EXCLUDED:
        price *= 1 + vat_rate
    return (price + markup).quantize(Decimal("0.01"))


def use_default_color_priority(filters: CarSearchFilters) -> bool:
    """Решает, применять ли приоритет популярных цветов."""
    if filters.color:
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


def select_best_candidate(
    candidates: list[LeasingCandidate], *, vat_rate: Decimal, markup: Decimal
) -> LeasingCandidate | None:
    """Выбирает лучшую карточку без дополнительных условий."""
    eligible = [
        item for item in candidates if item.listing.currency == "RUB" and item.score.is_finite()
    ]
    return min(
        eligible,
        key=lambda item: (
            -item.score,
            final_price(item, vat_rate, markup),
            item.listing.source,
            item.listing.external_id,
        ),
        default=None,
    )
