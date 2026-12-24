"""Сравнение городов заявки и объявления."""

import re

AVITO_ADDRESS_FIELD = "avito_listing_address"

_EXCLUDED_LOCATIONS = frozenset(
    {
        "чечня",
        "чеченская республика",
        "чеченская респ",
        "грозный",
        "аргун",
        "гудермес",
        "шали",
        "урус-мартан",
        "курчалой",
        "дагестан",
        "республика дагестан",
        "махачкала",
        "дербент",
        "каспийск",
        "хасавюрт",
        "буйнакск",
        "кизляр",
        "избербаш",
        "дагестанские огни",
        "кизилюрт",
        "южно-сухокумск",
        "донецк",
        "луганск",
        "владикавказ",
        "владивосток",
    }
)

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


def is_excluded_location(address: str | None) -> bool:
    """Проверяет город и регион во всех компонентах адреса, включая сокращения республик."""
    for part in re.split(r"[,;\n]", address or ""):
        location = normalize_city(part)
        if location in _EXCLUDED_LOCATIONS:
            return True
        if re.search(r"\b(?:дагестан|чечня)\b", location) and not re.match(
            r"^(?:ул\.?|улица|проспект|пер\.?|переулок)\s+",
            location,
        ):
            return True
    return False


def matches_city(actual: str | None, requested: str) -> bool:
    """Проверяет, что в карточке подтверждён один из запрошенных городов."""
    return actual is not None and normalize_city(actual) in requested_cities(requested)
