"""Проверка обозначения двигателя Audi по параметрам конкретной версии."""

import re

from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import model_comparison_key, normalize_taxonomy
from app.domain.vehicle_request import engine_volume

_FSI = re.compile(
    r"(?:(?P<index>45)|(?P<volume>2[.,]0))?\s*FSI"
    r"(?:\s+quattro)?(?:\s+S[\s-]*tronic)?",
    re.I,
)
_NO_TURBO = re.compile(
    r"\b(?:атмосферн\w*|без\s+(?:турб\w*|наддува|TFSI)|(?:только|строго)\s+(?:45\s*)?FSI|"
    r"не\s+(?:нужен\s+|предлагать\s+)?TFSI)\b",
    re.I,
)
_QUATTRO = re.compile(r"\bquattro\b", re.I)
_S_TRONIC = re.compile(r"\bS[\s-]*tronic\b", re.I)


def _confirmed_drivetrain(listing: CarListing, filters: CarSearchFilters, label: str) -> bool:
    """Сверяет привод и коробку, дополняя лишь отсутствующие поля явными обозначениями."""
    request = f"{filters.modification} {filters.search_request}"
    if filters.drive not in (None, "full", "quattro"):
        return False
    if not filters.drive and not _QUATTRO.search(request):
        return False
    if filters.transmission not in (None, "automatic", "robot", "s tronic", "s-tronic"):
        return False
    if filters.transmission in (None, "automatic") and not _S_TRONIC.search(request):
        return False

    attributes = listing.extra.get("attributes")
    drive = attributes.get("Привод") if isinstance(attributes, dict) else None
    if drive:
        if normalize_taxonomy("drive", str(drive)) not in ("full", "quattro"):
            return False
    elif not _QUATTRO.search(label):
        return False
    if listing.transmission:
        return listing.transmission == "robot" or bool(_S_TRONIC.fullmatch(listing.transmission))
    return bool(_S_TRONIC.search(label))


def matches_q3_fsi(listing: CarListing, filters: CarSearchFilters) -> bool:
    """Допускает пропуск T в заявке на Q3 2026 года только для подтверждённой версии 220 л.с."""
    if filters.brand != "Audi" or listing.brand != "Audi":
        return False
    requested = _FSI.fullmatch(filters.modification or "")
    if not requested or model_comparison_key("Audi", filters.model or "") != "q3":
        return False
    if listing.year != 2026 or (filters.year_from or filters.model_year) != listing.year:
        return False
    if filters.power_hp != 220 or listing.power_hp != 220:
        return False
    if listing.fuel_type not in (None, "petrol") or _NO_TURBO.search(
        f"{filters.search_request} {filters.preferences}",
    ):
        return False
    volume = filters.nominal_engine_volume_cm3 or filters.engine_volume_cm3
    if volume is None and requested["volume"]:
        volume = 2000
    actual = engine_volume(listing)
    if not actual or not 1950 <= actual < 2050 or volume not in (2000, actual):
        return False

    # Не берём индекс из свободного описания с упоминаниями других машин.
    attributes = listing.extra.get("attributes")
    attrs = attributes if isinstance(attributes, dict) else {}
    label = (
        f"{listing.title} {listing.model} {listing.extra.get('equipment_display', '')} "
        f"{attrs.get('Модификация', '')} {attrs.get('Двигатель', '')}"
    )
    if not re.search(r"\b(?:45\s*)?TFSI\b(?!\s+e\b)", label, re.I):
        return False
    indexes = set(re.findall(r"\b(\d{2})\s*TFSI\b", label, re.I))
    if (indexes or requested["index"]) and indexes != {"45"}:
        return False
    return _confirmed_drivetrain(listing, filters, label)
