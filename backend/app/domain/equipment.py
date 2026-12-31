"""Очистка списка оснащения автомобиля."""

import re


def _equipment_group(value: str) -> str | None:
    """Определяет только известные однозначные варианты одной опции.

    :param value: Исходное значение для проверки.
    :returns: Группа оснащения, если есть, иначе None.
    """
    patterns = {
        "панорама": r"панорамная крыша",
        "подогрев": r"подогрев сидений(?: \(передних и задних\))?",
        "вентиляция": r"(?:вентиляция передних сидений|вентиляция сидений \(передних\))",
        "полоса": r"(?:система )?помощ(?:ь|и) при смене полосы движения",
        "память": r"(?:14-позиционные сиденья с функцией памяти|комфортные сиденья \(14-позиционные\) с функцией памяти)",
    }
    return next((name for name, pattern in patterns.items() if re.fullmatch(pattern, value)), None)


def clean_equipment(equipment: list[str]) -> list[str]:
    """Удаляет коды производителя и очевидные повторы без потери уточнений.

    :param equipment: Опции оснащения автомобиля.
    :returns: Очищенный список опций.
    """
    result: list[str] = []
    for item in equipment:
        value = re.sub(
            r"^(?=[A-Z0-9]{3}\s)(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*\d)[A-Z0-9]{3}\s+",
            "",
            item.strip(),
        )
        value = " ".join(value.split())
        if not value:
            continue
        key = value.casefold().replace("ё", "е")
        group = _equipment_group(key)
        duplicate = next(
            (
                i
                for i, existing in enumerate(result)
                if existing.casefold().replace("ё", "е") == key
                or (
                    group is not None
                    and _equipment_group(existing.casefold().replace("ё", "е")) == group
                )
            ),
            None,
        )
        if duplicate is None:
            result.append(value)
        elif group and len(value) > len(result[duplicate]):
            result[duplicate] = value
    return result
