"""Оснащение и отображаемые характеристики автомобиля."""

import re

from pydantic import JsonValue

from app.domain.schemas import CarListing
from app.domain.taxonomy import normalize_brand, normalize_taxonomy
from app.quotes.models import VehicleInfo

MAX_PRINTED_FEATURES = 16
COLOR_LABELS = {
    "black": "Чёрный",
    "white": "Белый",
    "grey": "Серый",
    "silver": "Серебристый",
    "blue": "Синий",
    "red": "Красный",
    "green": "Зелёный",
    "brown": "Коричневый",
    "beige": "Бежевый",
    "yellow": "Жёлтый",
    "orange": "Оранжевый",
}


def _is_drive_type(item: str) -> bool:
    """Определяет отдельное указание типа привода, не затрагивая другие опции.

    :param item: Элемент текущей выборки.
    :returns: True, если распознан тип привода.
    """
    return bool(
        re.fullmatch(
            r"\s*(?:(?:полный|передний|задний)\s+привод|привод\s*[:—-]?\s*(?:полный|передний|задний|4wd|awd|fwd|rwd)|4wd|awd|fwd|rwd)\s*",
            item,
            re.IGNORECASE,
        )
    )


def proposal_features(listing: CarListing) -> list[str]:
    """Выбирает до шестнадцати коротких ключевых позиций оснащения для КП.

    :param listing: Карточка объявления.
    :returns: Оснащение для КП.
    """
    result: list[str] = []
    technical = re.compile(
        r"\bподвеск|кол[её]сн\w*\s+баз|топливн\w*\s+бак|"
        r"\b\d+\s+мест(?:а)?\b|\bмест\s*:\s*\d+",
        re.IGNORECASE,
    )
    catalog = listing.extra.get("catalog_equipment")
    catalog_items = (
        [item.strip() for item in catalog if isinstance(item, str) and item.strip()]
        if isinstance(catalog, list)
        else []
    )
    items = list(
        dict.fromkeys(
            item.strip()
            for item in listing.equipment
            if item.strip()
            and not _is_drive_type(item)
            and not technical.search(item)
            and not re.fullmatch(r"\d+\s+опци(?:я|и|й)", item.strip(), re.IGNORECASE)
        )
    )
    items.extend(
        f"{item} (по каталогу)"
        for item in catalog_items
        if not _is_drive_type(item)
        and not technical.search(item)
        and item.casefold() not in {value.casefold() for value in items}
    )
    preferences = (
        r"цифров\w*\s+(?:панел\w*|прибор\w*)|виртуальн\w*\s+(?:панел\w*|прибор\w*|cockpit)|virtual\s+cockpit",
        r"мультимеди\w*.*(?:экран|диспле|систем)|(?:экран|диспле\w*).*(?:мультимеди|сенсор)|сенсорн\w*\s+(?:экран|диспле)",
        r"многофункциональн\w*\s+рул|мультирул",
        r"панорам|sky\s*lounge",
        r"пневмоподвеск",
        r"камер\w*.*(?:360|кругов)|кругов\w*\s+обзор",
        r"массаж.*сиден|сиден\w*.*массаж",
        r"вентиляц\w*.*сиден|сиден\w*.*вентиляц",
        r"подогрев.*сиден|обогрев.*сиден|сиден\w*.*подогрев",
        r"автодоводчик|доводчик",
        r"адаптивн.*круиз",
        r"слеп\w*\s+зон|blind\s*spot|смен\w*\s+полос|удержани\w*\s+полос|"
        r"ассистент\w*\s+движени\w*\s+по\s+полос|помощ\w*.*полос",
        r"памят\w*.*(?:сиден|сидень|настроек)|(?:сиден\w*|сидень\w*).*памят",
        r"бесключев\w*|комфортн\w*\s+доступ|ключ\w*.*(?:доступ|запуск)",
        r"проекцион.*дисплей|проекц\w*\s+на\s+лобов",
        r"аудиосистем|harman|bang\s*\&\s*olufsen|bose|bowers",
        r"адаптивн.*фар|матричн\w*\s+фар|светодиодн.*фар",
        r"климат",
        r"carplay|android\s+auto",
        r"легкосплавн\w*\s+диск|лит\w*\s+диск",
        r"(?:кожан\w*|кож\w*|ч[её]рн\w*).*(?:обивк|сиден|салон)",
        r"камер\w*.*задн|парков|круиз|курсовой устойчивости|m\s*sport",
    )
    for pattern in preferences:
        for item in items:
            if len(item) <= 100 and item not in result and re.search(pattern, item, re.IGNORECASE):
                result.append(item)
                break
    result.extend(item for item in items if len(item) <= 100 and item not in result)
    return result[:MAX_PRINTED_FEATURES]


def display_equipment_feature(value: str) -> str:
    """Делает первую букву пункта заглавной, сохраняя написание остальных символов.

    :param value: Исходное обозначение из объявления.
    :returns: Название опции для КП.
    """
    for index, character in enumerate(value):
        if character.isalpha():
            return value[:index] + character.upper() + value[index + 1 :]
    return value


def display_trim(value: JsonValue) -> str:
    """Возвращает название комплектации, исключая счётчик опций.

    :param value: Исходное обозначение из объявления.
    :returns: Название комплектации для КП.
    """
    text = " ".join(str(value or "").replace("_", " ").split())
    if re.fullmatch(r"\d+\s+опци(?:я|и|й)", text, re.IGNORECASE):
        return ""
    return text


def display_model(value: str) -> str:
    """Преобразует код модели площадки в название для печати.

    :param value: Исходное обозначение из объявления.
    :returns: Модель для КП.
    """
    value = value.strip()
    if re.fullmatch(r"[A-Za-z]{1,3}_\d+[A-Za-z0-9-]*", value):
        value = value.replace("_", "-")
    value = " ".join(value.replace("_", " ").split())
    if re.fullmatch(r"[a-z]+-?\d+[a-z0-9-]*|[a-z]{2}|dbx", value):
        return value.upper()
    return value.title() if value.islower() and "-" not in value else value


def _name_pattern(value: str) -> str:
    """Разрешает в заголовке пробел или дефис между частями кода площадки.

    :param value: Исходное обозначение из объявления.
    :returns: Шаблон поиска названия.
    """
    return r"[\s-]+".join(re.escape(part) for part in re.split(r"[\s_-]+", value))


def display_vehicle(listing: CarListing) -> VehicleInfo:
    """Берёт написание из заголовка только при совпадении марки и модели с карточкой.

    :param listing: Карточка объявления.
    :returns: Данные автомобиля для отображения.
    """
    make = listing.brand
    model = listing.model
    attributes = listing.extra.get("attributes")
    heading = attributes.get("Заголовок") if isinstance(attributes, dict) else None
    pattern = re.compile(
        rf"(?<!\w)({_name_pattern(make)})\s+({_name_pattern(model)})(?!\w)",
        re.IGNORECASE,
    )
    for title in (heading, listing.title):
        if not isinstance(title, str):
            continue
        match = pattern.search(" ".join(title.split()))
        if match:
            if make.islower() or "_" in make:
                make = match[1]
            if model.islower() or "_" in model or (model.isupper() and not match[2].islower()):
                model = match[2]
            break
    if "_" in make:
        make = " ".join(part.title() if part.islower() else part for part in make.split("_"))
    make = normalize_brand(make) or make
    if make.islower():
        make = make.upper() if len(make) <= 3 else make.title()
    return VehicleInfo(make, display_model(model), listing.year)


def hero_trim(model: str, trim: str) -> str:
    """Убирает из строки комплектации повтор названия модели на обложке.

    :param model: Модель автомобиля.
    :param trim: Название комплектации.
    :returns: Комплектация для заголовка.
    """
    return re.sub(
        r"^" + re.escape(model) + r"(?=$|[\s,])\s*", "", trim, count=1, flags=re.IGNORECASE
    ).strip(" ,")


def display_color(value: JsonValue, photo_color: str | None = None) -> str:
    """Переводит цвет объявления или результат анализа фото в печатную подпись.

    :param value: Исходное обозначение из объявления.
    :param photo_color: Цвет по результату проверки фотографии.
    :returns: Название цвета для КП.
    """
    if isinstance(value, str):
        canonical = normalize_taxonomy("color", value)
        if canonical and canonical not in {
            "-",
            "—",
            "не указан",
            "не указана",
            "не указано",
            "нет данных",
            "неизвестно",
            "unknown",
            "none",
            "null",
            "n/a",
        }:
            return COLOR_LABELS.get(canonical, value.strip())
    inferred = COLOR_LABELS.get(photo_color or "")
    return inferred or ""
