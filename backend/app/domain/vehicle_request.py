"""Уточнение поколения, типа двигателя и уровня оснащения по исходной заявке."""

import re
from decimal import Decimal

from pydantic import HttpUrl

from app.domain.catalog_engine import CatalogModelYear
from app.domain.fuel import excludes_hybrids, requires_hybrid
from app.domain.location import requested_location
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import model_comparison_key, transmission_choices

_CAMRY = re.compile(
    r"\b(?:camry|камри|кэмри|кузов(?:е|а)?)\s*[-:№,–—]?\s*(75|85)(?!\w|[.,]\d)"
    r"(?!\s*(?:\d{3}\b|тыс|км|л\.?\s*с|млн|₽|руб|%))",
    re.I,
)
_LEVEL = re.compile(
    r"\b(?:максимальн(?:ая|ой|ую)|топов(?:ая|ой|ую)|полн(?:ый|ым|ом)\s+фарш\w*)\b",
    re.I,
)
_OPTIONAL = re.compile(
    r"\b(?:не|без|кроме|желательно|предпочтительно|возможно|можно|необязательно)"
    r"(?:\s+в)?(?:\s+комплектаци\w*)?\s*[:—–-]?\s*$",
    re.I,
)
_MODEL_YEAR = re.compile(
    r"\b(?:(?P<before>(?:18|19|20|21)\d{2})(?:\s*[-–]\s*(?:й|го))?\s+"
    r"(?:модельн\w*\s+(?:год\w*|г\.)|model\s+year)|"
    r"(?:модельн\w*\s+(?:год\w*|г\.)|model\s+year|my)\s*[:–—-]?\s*"
    r"(?P<after>(?:18|19|20|21)\d{2}))(?!\w)",
    re.I,
)
_MODEL_YEAR_CATALOG = {
    ("Audi", "q7", 2027): CatalogModelYear(
        year=2027,
        generation_labels=["G8", "III", "3 поколение", "третье поколение"],
        production_years=[2026],
        source=HttpUrl(
            "https://www.galimex.sk/wp-content/uploads/2026/11/Audi-Q7-NF-MJ27-30062026.pdf#page=6"
        ),
    ),
}


def requires_robot(text: str, transmission: str | None) -> bool:
    """Определяет, нужно ли уточнить распознанную коробку до робота.

    :param text: Фрагмент заявки об одном автомобиле.
    :param transmission: Распознанное условие или None при отсутствии значения.
    :returns: True для обязательного робота без перечисленных альтернатив с ним.
    """
    match = re.search(
        r"\b(?:коробк\w*|кпп)\s*[:—-]?\s*(?:робот\w*|dsg|dct)\b",
        text,
        re.IGNORECASE,
    )
    if not match or (transmission and "robot" in transmission_choices(transmission)):
        return False
    prefix = text[max(0, match.start() - 30) : match.start()].casefold()
    return not re.search(r"(?:не|без|желательно|предпочтительно|возможно)\s*$", prefix)


def requires_new_car(text: str) -> bool:
    """Отличает требование нового автомобиля от пожелания.

    :param text: Фрагмент заявки об одном автомобиле.
    :returns: True при явном требовании нового автомобиля.
    """
    match = re.search(r"(?<!\w)нов(?:ый|ая|ое|ую)\s+(?:автомобиль|машин\w*|авто)\b", text, re.I)
    if not match:
        return False
    prefix = text[max(0, match.start() - 24) : match.start()].casefold()
    return not re.search(r"(?:желательно|предпочтительно|возможно|не)\s*$", prefix)


def is_preferred_color(text: str, color: str) -> bool:
    """Распознаёт пожелание по цвету в ответе модели или строке заявки.

    :param text: Фрагмент заявки об одном автомобиле.
    :param color: Распознанное описание цвета кузова.
    :returns: True, если цвет следует учитывать как пожелание.
    """
    optional = re.compile(r"\b(?:желательно|предпочтительно)\b", re.I)
    return bool(optional.search(color)) or any(
        optional.search(line) and ("цвет" in line.casefold() or color.casefold() in line.casefold())
        for line in text.splitlines()
    )


def _normalize_year(filters: CarSearchFilters, text: str) -> None:
    """Исправляет перенос явно указанного модельного года в границы года выпуска.

    :param filters: Условия поиска автомобиля.
    :param text: Обрабатываемый текст.
    """
    years = _model_years(text)
    if len(years) != 1:
        return
    year = years.pop()
    filters.model_year = year
    remaining = _MODEL_YEAR.sub("", text)
    if not re.search(rf"\b{year}\b", remaining):
        if filters.year_from == year:
            filters.year_from = None
        if filters.year_to == year:
            filters.year_to = None


def _model_years(text: str) -> set[int]:
    """Извлекает явно подписанные модельные годы.

    :param text: Обрабатываемый текст.
    :returns: Уникальные числовые значения.
    """
    return {
        year
        for match in _MODEL_YEAR.finditer(text)
        if 1886 <= (year := int(match["before"] or match["after"])) <= 2100
    }


def catalog_model_year(filters: CarSearchFilters) -> CatalogModelYear | None:
    """Возвращает подтверждённую связь модельного года с поколением запрошенной модели.

    :param filters: Условия поиска автомобиля.
    :returns: Модельный год по каталогу, если есть, иначе None.
    """
    if filters.model_year is None or not filters.brand or not filters.model:
        return None
    key = (filters.brand, model_comparison_key(filters.brand, filters.model), filters.model_year)
    if entry := _MODEL_YEAR_CATALOG.get(key):
        return entry
    entry = filters.catalog_engine.model_year_generation if filters.catalog_engine else None
    return entry if entry and entry.year == filters.model_year else None


def matches_model_year(listing: CarListing, filters: CarSearchFilters) -> bool:
    """Сверяет явно указанный модельный год или подтверждённое каталогом поколение.

    :param listing: Карточка объявления.
    :param filters: Условия поиска автомобиля.
    :returns: True, если модельный год подходит.
    """
    if filters.model_year is None:
        return True
    years = _model_years(f"{listing.title}\n{listing.description_original or ''}")
    attributes = listing.extra.get("attributes")
    if isinstance(attributes, dict):
        for key in ("Модельный год", "Model year", "model_year"):
            if re.fullmatch(r"\d{4}", value := str(attributes.get(key, "")).strip()):
                years.add(int(value))
    if years:
        return years == {filters.model_year}
    entry = catalog_model_year(filters)
    if entry is None or (listing.year is not None and listing.year not in entry.production_years):
        return False
    if listing.brand != filters.brand or model_comparison_key(
        listing.brand, listing.model
    ) != model_comparison_key(filters.brand, filters.model or ""):
        return False
    return any(
        re.search(rf"(?<!\w){re.escape(label.strip())}(?!\w)", value, re.I)
        for label in entry.generation_labels
        if label.strip() and not label.strip().isdigit()
        for value in generation_labels(listing)
    )


def _normalize_displacement(filters: CarSearchFilters, text: str) -> None:
    """Восстанавливает номинальный литраж, если модель преобразовала его в точный объём.

    :param filters: Условия поиска автомобиля.
    :param text: Обрабатываемый текст.
    """
    volume = filters.engine_volume_cm3
    if volume is None or re.search(rf"\b{volume}\s*(?:см[³3]|cc\b|cm[³3])", text, re.I):
        return
    for match in re.finditer(r"(?<![\w.,])([1-9](?:[.,]\d)?)\s*л\b(?!\.?\s*с\b)", text, re.I):
        if Decimal(match[1].replace(",", ".")) * 1000 != volume:
            continue
        if re.search(
            r"(?:\b(?:от|до|минимум|максимум|не менее|не более)\s*|\d\s*[-–—]\s*)$",
            text[: match.start()],
            re.I,
        ) or re.match(r"\s*[-–—]\s*\d", text[match.end() :]):
            return
        filters.nominal_engine_volume_cm3 = volume
        filters.engine_volume_cm3 = None
        return


def normalize_search_constraints(filters: CarSearchFilters) -> None:
    """Уточняет географию и убирает дублирующий литраж из свежих и сохранённых параметров.

    :param filters: Условия поиска автомобиля.
    """
    filters.city = requested_location(filters.city, filters.search_request)
    if filters.nominal_engine_volume_cm3 and filters.modification:
        litres = filters.modification.replace(",", ".")
        if (
            re.fullmatch(r"[1-9]\.\d", litres)
            and Decimal(litres) * 1000 == filters.nominal_engine_volume_cm3
        ):
            filters.modification = None


def _maximum_requested(text: str) -> bool:
    """Отличает требование к оснащению от пожелания и ограничения цены или мощности.

    :param text: Обрабатываемый текст.
    :returns: True, если запрошена максимальная комплектация.
    """
    for match in _LEVEL.finditer(text):
        before, after = text[: match.start()], text[match.end() :]
        if _OPTIONAL.search(before) or re.match(
            r"\s*(?:комплектаци\w*\s+)?(?:не\s+(?:нужна|обязательна)|"
            r"по возможности|необязательна|желательна|или\b)",
            after,
            re.I,
        ):
            continue
        if (
            "фарш" in match[0].lower()
            or re.search(r"\bкомплектаци\w*\s*[:—–-]?\s*$", before, re.I)
            or re.match(r"\s*(?:комплектаци\w*|верси\w*)\b", after, re.I)
            or (
                not re.search(r"\b(?:цена|стоимость|мощность|скорость)\s*[:—–-]?\s*$", before, re.I)
                and re.match(r"[ \t]*(?:$|[\n,;.!])", after)
            )
        ):
            return True
    return False


def _normalize_lexus_lm(filters: CarSearchFilters) -> None:
    """Раскрывает сокращение LM 350 для заявок от 2024 года до обращения к каталогу.

    :param filters: Условия поиска автомобиля.
    """
    if filters.brand != "Lexus" or not filters.model:
        return
    year = filters.year_from or filters.model_year
    if not year or year < 2024 or excludes_hybrids(filters):
        return
    if filters.fuel_type not in (None, "hybrid", "petrol"):
        return
    volume = filters.nominal_engine_volume_cm3 or filters.engine_volume_cm3
    if volume and not 2450 <= volume < 2550:
        return
    model = model_comparison_key("Lexus", filters.model)
    badge = model_comparison_key("Lexus", filters.modification or "")
    if (model == "lm" and badge in {"350", "lm350", "lm350h"}) or (
        model in {"lm350", "lm350h"} and badge in {"", "350", "350h"}
    ):
        filters.model = "LM"
        filters.modification = "350h"


def _normalize_bmw_badge(filters: CarSearchFilters) -> None:
    """Отделяет индекс двигателя BMW после разбора комплектации.

    :param filters: Условия поиска, в которых сохраняется явно указанная модификация.
    """
    if filters.brand != "BMW" or not filters.model:
        return
    if match := re.fullmatch(r"(X[1-7])\s+(\d{2}[a-z])", filters.model, re.I):
        filters.model = match[1]
        filters.modification = filters.modification or match[2]


def normalize_vehicle_request(filters: CarSearchFilters) -> None:
    """Исправляет неоднозначные поля модели по явным указаниям клиента.

    :param filters: Условия поиска автомобиля.
    """
    _normalize_bmw_badge(filters)
    text = filters.search_request
    _normalize_year(filters, text)
    _normalize_displacement(filters, text)
    normalize_search_constraints(filters)
    if requires_hybrid(text):
        filters.fuel_type = "hybrid"
    _normalize_lexus_lm(filters)
    filters.trim_level = "maximum" if _maximum_requested(text) else None
    if filters.trim:
        name = re.sub(r"\bкомплектаци\w*\b", "", filters.trim, flags=re.I).strip(" —-:")
        if (
            _LEVEL.fullmatch(name)
            or name.casefold() in {"maximum", "max", "top", "топ"}
            and (filters.trim_level and name.casefold() not in text.casefold())
        ):
            filters.trim = None
    if filters.brand != "Toyota" or not re.match(
        r"^(?:camry|камри|кэмри)(?:\b|[78]5\b)",
        filters.model or "",
        re.I,
    ):
        return
    codes = {m[1] for m in _CAMRY.finditer(text) if not _OPTIONAL.search(text[: m.start()])}
    if len(codes) != 1:
        return
    code = codes.pop()
    filters.model = "Camry"
    filters.generation_code = "XV80" if code == "85" else "XV70"
    filters.restyling = filters.restyling or "any"
    for field in ("modification", "body_type", "trim"):
        if re.fullmatch(
            rf"(?:кузов\s*)?(?:{code}|{filters.generation_code})(?:\s+рест\w*)?",
            getattr(filters, field) or "",
            re.I,
        ):
            setattr(filters, field, None)
    volume = re.search(
        r"\b(?:мотор|двигатель)\s*[:—–-]?\s*([1-9](?:[.,]\d)?)\s*л\b(?!\.?\s*с\b)",
        text,
        re.I,
    )
    if volume and filters.engine_volume_cm3 is None and filters.nominal_engine_volume_cm3 is None:
        filters.nominal_engine_volume_cm3 = int(Decimal(volume[1].replace(",", ".")) * 1000)


def generation_labels(listing: CarListing) -> list[str]:
    """Собирает обозначения поколения из карточки без произвольного описания продавца.

    :param listing: Карточка объявления.
    :returns: Названия поколений.
    """
    labels = [listing.title, listing.model]
    attributes = listing.extra.get("attributes")
    if isinstance(attributes, dict):
        if listing.source == "avito" and isinstance(number := attributes.get("Поколение"), str):
            if re.fullmatch(r"[1-9]\d?", number.strip()):
                labels.append(f"{number} поколение")
        labels.extend(
            value
            for key in ("Поколение", "Заголовок", "Код кузова")
            if isinstance(value := attributes.get(key), str)
        )
    return labels


def camry_generation(listing: CarListing) -> str | None:
    """Определяет семейство Camry по индексу или нумерации конкретной площадки.

    :param listing: Карточка объявления.
    :returns: Поколение Camry, если есть, иначе None.
    """
    if listing.brand != "Toyota" or not re.match(r"^(?:camry|камри|кэмри)\b", listing.model, re.I):
        return None
    label = " ".join(generation_labels(listing))
    codes = set(re.findall(r"\b(?:XV|MXVH|AXVH|AXVA|MXVA)[ -]?(\d0)\b", label, re.I))
    if codes:
        return "XV" + codes.pop() if len(codes) == 1 else None
    if listing.source == "auto_ru":
        match = re.search(r"\bCamry\s+(VIII|IX)\b", label, re.I)
        if match:
            return "XV80" if match[1].upper() == "IX" else "XV70"
    if listing.source == "drom":
        match = re.search(r"\b(9|10)(?:-е)?\s+поколени\w*", label, re.I)
        if match:
            return "XV80" if match[1] == "10" else "XV70"
    return None


def engine_volume(listing: CarListing) -> int | None:
    """Возвращает рабочий объём в см³, включая округлённые литры из карточки.

    :param listing: Карточка объявления.
    :returns: Рабочий объём двигателя в см³, если есть, иначе None.
    """
    if listing.engine_volume_cm3 is not None:
        return listing.engine_volume_cm3
    display = str(listing.extra.get("engine_volume_display", ""))
    match = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*л", display)
    return int(Decimal(match[1].replace(",", ".")) * 1000) if match else None
