"""Проверка уровня комплектации в пределах конкретной версии автомобиля."""

import re
from dataclasses import dataclass
from enum import StrEnum

from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import model_comparison_key, restyling_from_label
from app.domain.vehicle_request import camry_generation, engine_volume, generation_labels


class TrimRank(StrEnum):
    """Отличает доказанный уровень от неоднозначного результата.

    :cvar MAXIMUM: Верхняя граница.
    :cvar LOWER: Более низкий уровень.
    :cvar UNKNOWN: Значение не определено.
    """

    MAXIMUM = "maximum"
    LOWER = "lower"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class TrimScope:
    """Задаёт границы сравнения заводских комплектаций.

    :ivar brand: Марка автомобиля.
    :ivar model: Модель автомобиля.
    :ivar year: Год выпуска автомобиля.
    :ivar generation: Поколение автомобиля.
    :ivar facelift: Вариант рестайлинга.
    :ivar market: Рынок поставки.
    :ivar fuel: Вид топлива.
    :ivar volume_cm3: Объём двигателя в кубических сантиметрах.
    """

    brand: str
    model: str
    year: int
    generation: str
    facelift: bool
    market: str
    fuel: str
    volume_cm3: int


type TrimTable = dict[str, TrimRank]


_DROM_FIELD = re.compile(r"(модель|комплектация)\s*[:–—-]\s*(.+)", re.I)
_LC300_MODEL = re.compile(
    r"(?:(?:toyota|тойота)\s+)?(?:land\s*cruiser|л[еа]нд\s*крузер|lc|лк)[ -]*300"
    r"(?:\s+series)?(?:\s+(.+))?",
    re.I,
)


def _drom_lc300_trim(listing: CarListing) -> str:
    """Читает явное название версии у продавца, исключая рекламу и противоречивые строки.

    :param listing: Карточка объявления.
    :returns: Комплектация Land Cruiser 300.
    """
    if listing.source != "drom" or listing.brand != "Toyota":
        return ""
    if model_comparison_key(listing.brand, listing.model) not in {"landcruiser", "landcruiser300"}:
        return ""
    premium = False
    for line in listing.description_original.splitlines():
        field = _DROM_FIELD.fullmatch(line.strip().lstrip("•*-–— ").strip())
        if not field:
            continue
        value = field[2].strip()
        if field[1].casefold() == "модель":
            model = _LC300_MODEL.fullmatch(value)
            if not model:
                return ""
            if not model[1]:
                continue
            value = model[1]
        if value.strip(' «»".').casefold() != "премиум":
            return ""
        premium = True
    return "Премиум" if premium else ""


def trim_name(listing: CarListing) -> str:
    """Предпочитает характеристики карточки явной строке из описания продавца.

    :param listing: Карточка объявления.
    :returns: Отображаемое название комплектации.
    """
    attrs = listing.extra.get("attributes")
    value = attrs.get("Комплектация") if isinstance(attrs, dict) else None
    value = value or listing.extra.get("equipment_display")
    name = " ".join(value.split())[:150] if isinstance(value, str) else ""
    return name or _drom_lc300_trim(listing)


def trim_key(name: str) -> str:
    """Сравнивает полные названия без учёта регистра, пробелов и разделителей.

    :param name: Имя для поиска или отображения.
    :returns: Ключ сравнения комплектаций.
    """
    return re.sub(r"[\W_]+", "", name.casefold().replace("ё", "е").replace("+", "plus"))


def matches_requested_trim(listing: CarListing, filters: CarSearchFilters) -> bool:
    """Сверяет комплектацию, учитывая краткое название Luxury у RAV4 шестого поколения.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :returns: True, если комплектация соответствует заявке.
    """
    requested = _requested_trim_key(filters.trim or "")
    name = trim_name(listing)
    actual = _requested_trim_key(name)
    if not requested or not actual:
        return False
    if requested in actual:
        return True
    return (
        requested == "luxuryedition"
        and filters.brand == "Toyota"
        and model_comparison_key(filters.brand, filters.model or "") == "rav4"
        and filters.generation is not None
        and "XA60" in filters.generation.codes
        and re.fullmatch(r"(?:2[.,]0 CVT (?:4WD|AWD) )?Luxury", name, re.I) is not None
    )


def _requested_trim_key(name: str) -> str:
    """Сохраняет правила поиска части названия комплектации из заявки.

    :param name: Имя для поиска или отображения.
    :returns: Ключ запрошенной комплектации.
    """
    key = re.sub(r"[^\w]+", "", name.casefold().replace("ё", "е"))
    return key.removeprefix("комплектация")


_MARKETS = {
    "Китай": r"china market|китай|китайского рынка|китайский рынок",
    "Россия": r"russian? market|россия|российского рынка|российский рынок",
    "Япония": r"japan market|япония|японского рынка|японский рынок",
    "США": r"us[a]? market|сша|американского рынка",
    "Европа": r"europe(?:an)? market|европа|европейского рынка",
    "Южная Корея": r"korean? market|южная корея|корейского рынка",
}


def trim_scope(listing: CarListing) -> TrimScope | None:
    """Извлекает рынок и поколение из карточки без подстановки страны продажи.

    :param listing: Карточка объявления.
    :returns: Область поиска комплектации, если есть, иначе None.
    """
    labels = generation_labels(listing)
    attrs = listing.extra.get("attributes")
    if isinstance(attrs, dict):
        labels.extend(str(attrs.get(key, "")) for key in ("Рынок", "Рынок сбыта"))
    text = " ".join(labels)
    markets = [m for m, pattern in _MARKETS.items() if re.search(rf"\b(?:{pattern})\b", text, re.I)]
    camry = camry_generation(listing)
    generation = camry
    if not generation:
        codes = {
            code.upper() for code in re.findall(r"\(([A-Z]{1,5}[- ]?\d{1,4}[A-Z]?)\)", text, re.I)
        }
        if isinstance(attrs, dict):
            for key in ("Поколение", "Код кузова"):
                code = str(attrs.get(key, "")).strip().upper()
                if re.fullmatch(r"[A-Z]{1,5}[- ]?\d{1,4}[A-Z]?", code):
                    codes.add(code)
        if len(codes) == 1:
            generation = codes.pop()
    volume = engine_volume(listing)
    if not (len(markets) == 1 and listing.year and generation and listing.fuel_type and volume):
        return None
    return TrimScope(
        listing.brand,
        "Camry" if camry else listing.model,
        listing.year,
        generation,
        any(restyling_from_label(label) for label in labels),
        markets[0],
        listing.fuel_type,
        volume,
    )


# Срез https://www.drom.ru/catalog/toyota/camry/g_2026_25102/ для 2.0 HEV.
# Спортивную ветку HXS оставляем на проверку из-за различия линеек GAC Toyota.
_CAMRY_CHINA = {
    trim_key(alias): rank
    for rank, aliases in (
        (TrimRank.MAXIMUM, ("2.0HG CVT Premium", "HG Premium", "HG", "Premium")),
        (TrimRank.UNKNOWN, ("2.0HXS CVT Sport Plus", "HXS", "Sport Plus", "Sports Plus")),
        (
            TrimRank.LOWER,
            (
                "2.0HE CVT Elite",
                "Elite",
                "2.0HGVP CVT Luxury",
                "Luxury",
                "2.0HSE CVT Sport Lite",
                "Sport Lite",
                "2.0HS CVT Sport",
                "Sport",
            ),
        ),
    )
    for alias in aliases
}


def known_trim_table(scope: TrimScope) -> TrimTable | None:
    """Возвращает проверенный справочник только для соответствующей версии и года.

    :param scope: Область поиска в каталоге комплектаций.
    :returns: Известная таблица комплектаций, если есть, иначе None.
    """
    if (
        scope.brand == "Toyota"
        and scope.model == "Camry"
        and scope.generation == "XV80"
        and scope.facelift
        and scope.market == "Китай"
        and scope.year == 2026
        and scope.fuel == "hybrid"
        and abs(scope.volume_cm3 - 2000) <= 50
    ):
        return _CAMRY_CHINA
    return None
