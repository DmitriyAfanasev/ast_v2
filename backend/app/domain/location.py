"""Сравнение городов заявки и объявления."""

import re

_ALIASES = {
    "мск": "москва",
    "спб": "санкт-петербург",
    "петербург": "санкт-петербург",
    "санкт петербург": "санкт-петербург",
    "екб": "екатеринбург",
}


def normalize_city(value: str) -> str:
    """Приводит название города к форме для точного сравнения."""
    city = value.casefold().replace("ё", "е").replace("–", "-").replace("—", "-")
    city = re.sub(r"^(?:г\.\s*|г\s+|город\s+)", "", " ".join(city.split()))
    return _ALIASES.get(city, city)


def requested_cities(value: str | None) -> tuple[str, ...]:
    """Разбивает строку фильтра на уникальные города в порядке заявки."""
    if not value:
        return ()
    return tuple(
        dict.fromkeys(
            city
            for part in re.split(r"[,;/]|\s+(?:или|и)\s+", value, flags=re.IGNORECASE)
            if (city := normalize_city(part))
        )
    )


def matches_city(actual: str | None, requested: str) -> bool:
    """Проверяет, что в карточке подтверждён один из запрошенных городов."""
    return actual is not None and normalize_city(actual) in requested_cities(requested)
