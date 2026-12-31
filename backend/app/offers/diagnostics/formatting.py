"""Строки сводки по исходной и повторным попыткам поиска."""

from app.domain.fuel import fuel_alternatives
from app.domain.mercedes import e_class_search_indexes
from app.domain.photo_colors import (
    COLOR_NAMES,
    PhotoColorRequirements,
)
from app.domain.schemas import CarSearchFilters
from app.domain.vehicle_request import catalog_model_year

_FUELS = {
    "petrol": "бензин",
    "diesel": "дизель",
    "hybrid": "гибрид",
    "electric": "электро",
    "lpg": "газ",
}


def _generation(filters: CarSearchFilters) -> list[str]:
    """Описывает поколение и параметры двигателя.

    :param filters: Условия поиска автомобиля.
    :returns: Описание поколения и двигателя.
    """
    lines: list[str] = []
    if filters.generation_code:
        lines.append(f"• Поколение — {filters.generation_code}")
    if filters.generation:
        lines.append(f"• Поколение — {filters.generation.label}")
    if filters.restyling:
        number = "" if filters.restyling == "any" else f" № {filters.restyling}"
        lines.append(f"• Рестайлинг{number} обязателен")
    if filters.power_hp is not None:
        lines.append(f"• Мощность — от {filters.power_hp} л.с.")
    if filters.engine_volume_cm3:
        lines.append(f"• Объём двигателя — {filters.engine_volume_cm3} см³")
    if filters.nominal_engine_volume_cm3:
        liters = f"{filters.nominal_engine_volume_cm3 / 1000:.1f}".replace(".", ",")
        lines.append(f"• Объём двигателя — {liters} л (номинально)")
    return lines


def _catalog(filters: CarSearchFilters) -> list[str]:
    """Дополняет явные требования данными каталога.

    :param filters: Условия поиска автомобиля.
    :returns: Уточнения из каталога.
    """
    lines: list[str] = []
    if engine := filters.catalog_engine:
        facts = []
        if engine.displacement_cm3 and filters.engine_volume_cm3 is None:
            facts.append(f"{engine.displacement_cm3} см³")
        if engine.power_hp and filters.power_hp is None:
            powers = ", ".join(str(hp) for hp in sorted(set(engine.power_hp)))
            facts.append(f"{powers} л.с.")
        if engine.marketplace_fuels and not filters.fuel_type:
            facts.extend(_FUELS[fuel] for fuel in dict.fromkeys(engine.marketplace_fuels))
        if engine.drive and not filters.drive:
            facts.append(
                {"full": "полный привод", "front": "передний привод", "rear": "задний привод"}[
                    engine.drive
                ]
            )
        if facts:
            lines.append("• По данным каталога для поиска — " + ", ".join(facts))
    return lines


def _trim(filters: CarSearchFilters) -> list[str]:
    """Описывает комплектацию и варианты модификации.

    :param filters: Условия поиска автомобиля.
    :returns: Описание комплектации и модификации.
    """
    lines: list[str] = []
    indexes = e_class_search_indexes(filters)
    if filters.trim:
        lines.append(f"• Название комплектации — {filters.trim}")
    if filters.trim_level == "maximum":
        lines.append("• Комплектация — максимальная для данного рынка и двигателя")
    if len(indexes) > 1:
        variants = ", ".join(f"E {index}" for index in indexes)
        lines.append(f"• Отдельные поиски — {variants}")
    elif filters.modification:
        lines.append(f"• Модификация — {filters.modification}")
    return lines


def _colors(filters: CarSearchFilters, requested: PhotoColorRequirements) -> list[str]:
    """Описывает покрытия и цвета кузова и салона.

    :param filters: Условия поиска автомобиля.
    :param requested: Требования к цвету кузова и салона.
    :returns: Описание цветов кузова и салона.
    """
    lines: list[str] = []
    if filters.search_colors:
        colors = " или ".join(COLOR_NAMES.get(color, color) for color in filters.search_colors)
        lines.append(f"• Цвет кузова — {colors}")
    for color, finish in requested.body.coatings:
        if label := finish.description():
            lines.append(f"• Покрытие кузова ({COLOR_NAMES.get(color, color)}) — {label}")
    for label, rule in (("кузова", requested.body), ("салона", requested.interior)):
        if rule.allowed and (label == "салона" or not filters.search_colors):
            names = " или ".join(COLOR_NAMES.get(color, color) for color in rule.allowed)
            lines.append(f"• Цвет {label} — {names}")
        if rule.excluded:
            names = ", ".join(COLOR_NAMES.get(color, color) for color in rule.excluded)
            lines.append(f"• Исключены цвета {label} — {names}")
    return lines


def has_preferences(filters: CarSearchFilters, requested: PhotoColorRequirements) -> bool:
    """Определяет, нужно ли отмечать снятие пожеланий при расширении поиска.

    :param filters: Условия поиска автомобиля.
    :param requested: Требования к цвету кузова и салона.
    :returns: True, если указаны предпочтения.
    """
    return bool(
        filters.trim
        or filters.trim_level
        or filters.search_colors
        or requested.body.allowed
        or requested.interior.allowed
    )


def attempt_details(filters: CarSearchFilters) -> list[str]:
    """Форматирует год, пробег и период публикации для одной попытки.

    :param filters: Условия поиска автомобиля.
    :returns: Подробности попытки.
    """
    attempt = []
    if filters.model_year is not None:
        attempt.append(f"Модельный год — {filters.model_year}")
    if generation := catalog_model_year(filters):
        attempt.append(f"Поколение по каталогу — {generation.generation_labels[0]}")
    if filters.year_from is not None and filters.year_to is not None:
        year = (
            str(filters.year_from)
            if filters.year_from == filters.year_to
            else f"{filters.year_from}–{filters.year_to}"
        )
        attempt.append(f"Год выпуска — {year}")
    elif filters.year_from is not None:
        attempt.append(f"Год выпуска — от {filters.year_from}")
    elif filters.year_to is not None:
        attempt.append(f"Год выпуска — до {filters.year_to}")
    if filters.search_max_mileage_km is not None:
        mileage = f"{filters.search_max_mileage_km:,}".replace(",", " ")
        attempt.append(f"Пробег — до {mileage} км")
    if filters.search_recent_days is not None:
        attempt.append(f"Период публикации — последние {filters.search_recent_days} дн.")
    return attempt


def initial_search(
    filters: CarSearchFilters,
    requested: PhotoColorRequirements,
    attempt: list[str],
) -> tuple[str, ...]:
    """Формирует начальную сводку в порядке отображения сотруднику.

    :param filters: Условия поиска автомобиля.
    :param requested: Требования к цвету кузова и салона.
    :param attempt: Сведения о попытке поиска.
    :returns: Варианты для сопоставления.
    """
    query = " ".join(part for part in (filters.brand, filters.model) if part)
    regions = filters.city or "все регионы России"
    lines = [
        f"Поиск по запросу «{query}»" if query else "Параметры поиска",
        "• Раздел площадок — «Все»",
        f"• География — {regions}",
    ]
    lines.extend(_generation(filters))
    lines.extend(_catalog(filters))
    lines.extend(_trim(filters))
    lines.extend(_colors(filters, requested))
    if filters.fuel_type:
        fuels = " или ".join(
            _FUELS.get(fuel, fuel) for fuel in fuel_alternatives(filters.fuel_type)
        )
        lines.append(f"• Топливо — {fuels}")
    lines.extend(f"• {part}" for part in attempt)
    if filters.search_in_stock:
        lines.append("• Наличие — в наличии, непроданные")
    if filters.search_no_damage:
        lines.append("• Состояние — не битые")
    return tuple(lines)
