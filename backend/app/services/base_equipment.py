"""Заводское оснащение, общее для всех версий указанного поколения на рынке."""

from functools import lru_cache

from app.domain.schemas import CarListing

# BMW Deutschland, X5, декабрь 2026, раздел Serienausstattung, все пять колонок.
# https://www.bmw.de/content/dam/bmw/marketDE/bmw_de/new-vehicles/pricelists/preisliste-bmwx5.pdf
_STANDARD = {
    ("bmw", "x5", 2026, "g65", "de"): (
        "Многофункциональный руль",
        "Подогрев руля",
        "Электрорегулировка передних сидений",
        "Память положения водительского сиденья",
    ),
}


@lru_cache(maxsize=256)
def _lookup(
    brand: str,
    model: str,
    year: int,
    generation: str,
    market: str,
) -> tuple[str, ...]:
    """Возвращает только подтверждённое пересечение для всех двигателей и комплектаций.

    :param brand: Марка автомобиля.
    :param model: Модель автомобиля.
    :param year: Год выпуска автомобиля.
    :param generation: Поколение автомобиля.
    :param market: Рынок поставки.
    :returns: Варианты для сопоставления.
    """
    return _STANDARD.get((brand, model, year, generation, market), ())


def base_equipment(listing: CarListing) -> tuple[str, ...]:
    """Ищет заводскую базу по рынку поставки, не подставляя страну продавца.

    :param listing: Карточка объявления.
    :returns: Базовые опции.
    """
    attributes = listing.extra.get("attributes")
    if not isinstance(attributes, dict) or not listing.year:
        return ()
    generation = str(attributes.get("Поколение") or "").strip().casefold()
    market = str(attributes.get("Рынок") or attributes.get("Рынок сбыта") or "").strip().casefold()
    return _lookup(
        listing.brand.casefold(),
        listing.model.casefold(),
        listing.year,
        generation,
        "de" if market == "германия" else market,
    )
