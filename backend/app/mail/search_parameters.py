"""Параметры из письма и отдельно сохранённые условия поиска на площадках."""

import re
from typing import TypedDict

from app.domain.photo_colors import COLOR_NAMES
from app.domain.schemas import CarSearchFilters


class SearchParameter(TypedDict):
    """Параметр с читаемым названием и единицей измерения в значении.

    :ivar label: Подпись для отображения.
    :ivar value: Исходное значение для проверки.
    """

    label: str
    value: str


class VehicleParameters(TypedDict):
    """Условия одной позиции в исходном порядке автомобилей из письма.

    :ivar vehicle: Обозначение автомобиля.
    :ivar fields: Поля для обработки.
    """

    vehicle: str
    fields: list[SearchParameter]


_LABELS = {
    **COLOR_NAMES,
    "matte": "матовый",
    "metallic": "металлик",
    "pearl": "перламутровый",
    "satin": "сатиновый",
    "gloss": "глянцевый",
    "new": "новый",
    "used": "с пробегом",
    "front": "передний",
    "full": "полный",
    "rear": "задний",
    "automatic": "автомат",
    "manual": "механика",
    "cvt": "вариатор",
    "robot": "робот",
    "left": "слева",
    "right": "справа",
    "petrol": "бензин",
    "diesel": "дизель",
    "hybrid": "гибрид",
    "electric": "электро",
    "lpg": "газ",
    "sedan": "седан",
    "suv": "внедорожник",
    "hatchback": "хэтчбек",
}


def _localized(value: str | None) -> str:
    """Переводит коды характеристик и сохраняет неизвестные варианты без догадок.

    :param value: Исходное значение для проверки.
    :returns: Локализованное значение.
    """
    return re.sub(
        r"\b[a-z]+\b",
        lambda word: _LABELS.get(word[0].lower(), word[0]),
        value or "",
        flags=re.I,
    )


def _years(start: int | None, end: int | None) -> str:
    """Различает точный год выпуска и границы диапазона.

    :param start: Начальная граница.
    :param end: Конечная граница.
    :returns: Обозначение годов выпуска.
    """
    if start and end:
        return str(start) if start == end else f"{start}–{end}"
    if start:
        return f"от {start}"
    return f"до {end}" if end else ""


def extracted_parameters(filters: CarSearchFilters) -> VehicleParameters:
    """Фиксирует разбор до подстановки пробега, года и каталога, без копии переписки.

    :param filters: Условия поиска автомобиля.
    :returns: Извлечённые параметры автомобиля.
    """
    vehicle = " ".join(part for part in (filters.brand, filters.model) if part)
    mileage = filters.max_mileage_km
    nominal = filters.nominal_engine_volume_cm3
    budget = filters.budget_rub
    restyling = filters.restyling
    values = {
        "Модификация": filters.modification,
        "Комплектация": filters.trim,
        "Уровень комплектации": "максимальная" if filters.trim_level == "maximum" else "",
        "Поколение": filters.generation_code,
        "Рестайлинг": "обязателен" if restyling == "any" else str(restyling or ""),
        "Год выпуска": _years(filters.year_from, filters.year_to),
        "Модельный год": str(filters.model_year or ""),
        "Бюджет": f"до {budget:,} ₽".replace(",", " ") if budget else "",
        "НДС": "включён в цену" if filters.vat_required else "",
        "География": filters.city,
        "Состояние": _localized(filters.vehicle_condition),
        "Пробег": f"до {mileage:,} км".replace(",", " ") if mileage is not None else "",
        "Кузов": _localized(filters.body_type),
        "Топливо": _localized(filters.fuel_type),
        "Объём двигателя": f"{filters.engine_volume_cm3} см³" if filters.engine_volume_cm3 else "",
        "Номинальный объём": f"{nominal / 1000:g} л".replace(".", ",") if nominal else "",
        "Мощность": f"от {filters.power_hp} л.с." if filters.power_hp is not None else "",
        "Коробка передач": _localized(filters.transmission),
        "Привод": _localized(filters.drive),
        "Руль": _localized(filters.steering_wheel),
        "Цвет кузова": _localized(filters.color),
        "Желательный цвет": _localized(" или ".join(filters.preferred_body_colors)),
        "Исключить цвет кузова": _localized(", ".join(filters.excluded_body_colors)),
        "Цвет салона": _localized(" или ".join(filters.interior_colors)),
        "Исключить цвет салона": _localized(", ".join(filters.excluded_interior_colors)),
        "Пожелания": filters.preferences,
    }
    return VehicleParameters(
        vehicle=vehicle,
        fields=[
            SearchParameter(label=label, value=value.strip())
            for label, value in values.items()
            if value and value.strip()
        ],
    )


def saved_searches(summary: str | None) -> list[VehicleParameters]:
    """Читает условия и расширения из сводки, исключая результаты КП, ссылки и ошибки.

    :param summary: Краткое описание результата.
    :returns: Параметры сохранённых поисков.
    """
    searches: list[VehicleParameters] = []
    current: VehicleParameters | None = None
    for line in (summary or "").splitlines():
        if match := re.fullmatch(r"Поиск по запросу «(.+)»", line.removeprefix("• ")):
            current = VehicleParameters(vehicle=match[1], fields=[])
            searches.append(current)
            continue
        if current is None or not line.startswith("• "):
            continue
        text = line.removeprefix("• ")
        label, separator, value = text.partition(" — ")
        if text.startswith("Повторный поиск. "):
            label, value = "Повторный поиск", text.removeprefix("Повторный поиск. ")
        elif text.startswith("Рестайлинг"):
            label, value = "Рестайлинг", text.removeprefix("Рестайлинг ")
        elif not separator or label in {"КП", "Цена в КП"} or "₽" in text or "://" in text:
            continue
        current["fields"].append(SearchParameter(label=label, value=value))
    return searches
