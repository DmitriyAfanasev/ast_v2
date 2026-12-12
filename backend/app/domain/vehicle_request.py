"""Уточнение поколения, типа двигателя и уровня оснащения по исходной заявке."""

import re
from decimal import Decimal

from app.domain.fuel import requires_hybrid
from app.domain.schemas import CarListing, CarSearchFilters

_CAMRY = re.compile(
    r"\b(?:camry|камри|кэмри|кузов(?:е|а)?)\s*[-:№,–—]?\s*(75|85)(?!\w|[.,]\d)"
    r"(?!\s*(?:\d{3}\b|тыс|км|л\.?\s*с|млн|₽|руб|%))",
    re.I,
)
_LEVEL = re.compile(
    r"\b(?:максимальн(?:ая|ой|ую)|топов(?:ая|ой|ую)|полн(?:ый|ым|ом)\s+фарш\w*)\b",
    re.I,
)
_OPTIONAL = re.compile(
    r"\b(?:не|без|кроме|желательно|предпочтительно|возможно|можно|необязательно)"
    r"(?:\s+в)?(?:\s+комплектаци\w*)?\s*[:—–-]?\s*$",
    re.I,
)


def _maximum_requested(text: str) -> bool:
    """Отличает требование к оснащению от пожелания и ограничения цены или мощности."""
    for match in _LEVEL.finditer(text):
        before, after = text[: match.start()], text[match.end() :]
        if _OPTIONAL.search(before) or re.match(
            r"\s*(?:комплектаци\w*\s+)?(?:не\s+(?:нужна|обязательна)|"
            r"по возможности|необязательна|желательна|или\b)",
            after,
            re.I,
        ):
            continue
        if (
            "фарш" in match[0].lower()
            or re.search(r"\bкомплектаци\w*\s*[:—–-]?\s*$", before, re.I)
            or re.match(r"\s*(?:комплектаци\w*|верси\w*)\b", after, re.I)
            or (
                not re.search(r"\b(?:цена|стоимость|мощность|скорость)\s*[:—–-]?\s*$", before, re.I)
                and re.match(r"[ \t]*(?:$|[\n,;.!])", after)
            )
        ):
            return True
    return False


def normalize_vehicle_request(filters: CarSearchFilters) -> None:
    """Исправляет неоднозначные поля модели по явным указаниям клиента."""
    text = filters.search_request
    if requires_hybrid(text):
        filters.fuel_type = "hybrid"
    filters.trim_level = "maximum" if _maximum_requested(text) else None
    if filters.trim:
        name = re.sub(r"\bкомплектаци\w*\b", "", filters.trim, flags=re.I).strip(" —-:")
        if (
            _LEVEL.fullmatch(name)
            or name.casefold() in {"maximum", "max", "top", "топ"}
            and (filters.trim_level and name.casefold() not in text.casefold())
        ):
            filters.trim = None
    if filters.brand != "Toyota" or not re.match(
        r"^(?:camry|камри|кэмри)(?:\b|[78]5\b)",
        filters.model or "",
        re.I,
    ):
        return
    codes = {m[1] for m in _CAMRY.finditer(text) if not _OPTIONAL.search(text[: m.start()])}
    if len(codes) != 1:
        return
    code = codes.pop()
    filters.model = "Camry"
    filters.generation_code = "XV80" if code == "85" else "XV70"
    filters.restyling = filters.restyling or "any"
    for field in ("modification", "body_type", "trim"):
        if re.fullmatch(
            rf"(?:кузов\s*)?(?:{code}|{filters.generation_code})(?:\s+рест\w*)?",
            getattr(filters, field) or "",
            re.I,
        ):
            setattr(filters, field, None)
    volume = re.search(
        r"\b(?:мотор|двигатель)\s*[:—–-]?\s*([1-9](?:[.,]\d)?)\s*л\b(?!\.?\s*с\b)",
        text,
        re.I,
    )
    if volume:
        filters.engine_volume_cm3 = int(Decimal(volume[1].replace(",", ".")) * 1000)


def generation_labels(listing: CarListing) -> list[str]:
    """Собирает обозначения поколения из карточки без произвольного описания продавца."""
    labels = [listing.title, listing.model]
    attributes = listing.extra.get("attributes")
    if isinstance(attributes, dict):
        labels.extend(
            value
            for key in ("Поколение", "Заголовок", "Код кузова")
            if isinstance(value := attributes.get(key), str)
        )
    return labels


def camry_generation(listing: CarListing) -> str | None:
    """Определяет семейство Camry по индексу или нумерации конкретной площадки."""
    if listing.brand != "Toyota" or not re.match(r"^(?:camry|камри|кэмри)\b", listing.model, re.I):
        return None
    label = " ".join(generation_labels(listing))
    codes = set(re.findall(r"\b(?:XV|MXVH|AXVH|AXVA|MXVA)[ -]?(\d0)\b", label, re.I))
    if codes:
        return "XV" + codes.pop() if len(codes) == 1 else None
    if listing.source == "auto_ru":
        match = re.search(r"\bCamry\s+(VIII|IX)\b", label, re.I)
        if match:
            return "XV80" if match[1].upper() == "IX" else "XV70"
    if listing.source == "drom":
        match = re.search(r"\b(9|10)(?:-е)?\s+поколени\w*", label, re.I)
        if match:
            return "XV80" if match[1] == "10" else "XV70"
    return None


def engine_volume(listing: CarListing) -> int | None:
    """Возвращает рабочий объём в см³, включая округлённые литры из карточки."""
    if listing.engine_volume_cm3 is not None:
        return listing.engine_volume_cm3
    display = str(listing.extra.get("engine_volume_display", ""))
    match = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*л", display)
    return int(Decimal(match[1].replace(",", ".")) * 1000) if match else None
