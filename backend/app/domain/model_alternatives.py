"""Разбор нескольких допустимых моделей в одном запросе."""

import re


def model_alternatives(model: str | None) -> tuple[str, ...]:
    """Возвращает модели из условия «или», сохраняя одиночное название целиком.

    :param model: Модель автомобиля.
    :returns: Варианты для сопоставления.
    """
    if not model:
        return ()
    parts = tuple(part.strip() for part in re.split(r"\s+или\s+", model, flags=re.I))
    if len(parts) < 2 or len(parts) > 3 or not all(parts):
        return (model,)
    return tuple(dict.fromkeys(parts))
