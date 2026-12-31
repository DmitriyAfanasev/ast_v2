"""Сравнение городов заявки и объявления."""

import re

from app.domain.central_district import CENTRAL_CITIES, CENTRAL_REGIONS
from app.domain.schemas import CarListing

AVITO_ADDRESS_FIELD = "avito_listing_address"
CENTRAL_DISTRICT = "ЦФО"
_DISTRICT = re.compile(r"\b(?:цфо|центральн(?:ый|ом)\s+федеральн(?:ый|ом)\s+округ(?:е)?)\b", re.I)
_NOT_REQUIRED = re.compile(
    r"\b(?:не|вне|кроме|исключая|без|желательно|предпочтительно|например)(?:\s+в)?\s*$",
    re.I,
)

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
    """Приводит название города к форме для точного сравнения.

    :param value: Исходное значение для проверки.
    :returns: Унифицированное название города.
    """
    city = value.casefold().replace("ё", "е").replace("–", "-").replace("—", "-")
    city = re.sub(r"^(?:г\.\s*|г\s+|город\s+)", "", " ".join(city.split()))
    if _DISTRICT.fullmatch(city):
        return CENTRAL_DISTRICT.casefold()
    return _ALIASES.get(city, city)


def requested_location(city: str | None, text: str) -> str | None:
    """Восстанавливает округ по тексту конкретной позиции, сохраняя более точный город.

    :param city: Населённый пункт поиска.
    :param text: Обрабатываемый текст.
    :returns: Запрошенное место, если есть, иначе None.
    """
    if city:
        return CENTRAL_DISTRICT if _DISTRICT.fullmatch(city.strip()) else city
    for match in _DISTRICT.finditer(text):
        before = text[max(0, match.start() - 40) : match.start()]
        if not _NOT_REQUIRED.search(before):
            return CENTRAL_DISTRICT
    return None


def requested_cities(value: str | None) -> tuple[str, ...]:
    """Разбивает строку фильтра на уникальные города в порядке заявки.

    :param value: Исходное значение для проверки.
    :returns: Города из запроса.
    """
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
    """Проверяет город и регион во всех компонентах адреса, включая сокращения республик.

    :param address: Адрес для проверки.
    :returns: True, если местоположение исключено.
    """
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


def includes_central_district(requested: str | None) -> bool:
    """Определяет явное ограничение по ЦФО среди допустимых местоположений.

    :param requested: Требование из заявки.
    :returns: True, если охвачен Центральный округ.
    """
    return CENTRAL_DISTRICT.casefold() in requested_cities(requested)


def _in_central_district(address: str) -> bool:
    """Проверяет область, а при её отсутствии — однозначное название города.

    :param address: Адрес для проверки.
    :returns: True, если город относится к Центральному округу.
    """
    parts = [normalize_city(part) for part in address.split(",")]
    for part in parts:
        region = re.fullmatch(r"(.+?)\s+обл(?:асть|\.)?", part)
        if region:
            return region[1] in CENTRAL_REGIONS
    return any(part in CENTRAL_CITIES for part in parts)


def matches_city(actual: str | None, requested: str, *, address: str | None = None) -> bool:
    """Проверяет, что в карточке подтверждён нужный город или регион ЦФО.

    :param actual: Фактически обнаруженное значение.
    :param requested: Требование из заявки.
    :param address: Адрес для проверки.
    :returns: True, если город подходит.
    """
    if not actual:
        return False
    cities = requested_cities(requested)
    if CENTRAL_DISTRICT.casefold() in cities and _in_central_district(address or actual):
        return True
    return normalize_city(actual) in cities


def matches_listing_city(listing: CarListing, requested: str) -> bool:
    """Учитывает область из исходного адреса при отборе одноимённых городов.

    :param listing: Карточка объявления.
    :param requested: Требование из заявки.
    :returns: True, если местоположение объявления подходит.
    """
    address = listing.extra.get(AVITO_ADDRESS_FIELD)
    return matches_city(
        listing.city,
        requested,
        address=address if isinstance(address, str) else None,
    )
