"""Заявления продавца и сравнение опций без присвоения заводской комплектации."""

import re
from dataclasses import dataclass

from app.domain.schemas import CarListing
from app.domain.taxonomy import restyling_from_label
from app.domain.trim import TrimScope, known_trim_table, trim_key, trim_name
from app.domain.vehicle_request import camry_generation, engine_volume, generation_labels

_MAXIMUM = re.compile(
    r"\b(?:(?:максимальн|топов)\w*\s+(?:заводск\w*\s+)?(?:комплектаци\w*|верси\w*)"
    r"|комплектаци\w*\s*[:—–-]?\s*(?:максимальн|топов)\w*"
    r"|полный\s+фарш|максималка|full[\s-]*max)\b",
    re.I,
)
_NEGATIVE = re.compile(
    r"\b(?:не|нет|без(?!\s+пробега)|кроме|отсутствует|вместо|возможн\w*|под заказ|привез[её]м|"
    r"доступн\w*|предлагаем|можно|установим|доплат\w*)\b",
    re.I,
)
_DESCRIPTIVE = {
    "максимальная",
    "максимальнаякомплектация",
    "топовая",
    "топоваякомплектация",
    "fullmax",
    "полныйфарш",
    "максималка",
}
_CAMRY_BODY = re.compile(
    r"(?:(?:toyota\s+)?(?:camry|камри)\s+)?(?:кузов\s*)?(?:xv\s*)?[78][05]"
    r"(?:[\s,()/-]+(?:20\d{2}|рест\w*|facelift|года?))*[.) ]*",
    re.I,
)


def seller_claims_maximum(listing: CarListing) -> bool:
    """Распознаёт прямое утверждение о машине, исключая отрицания и привоз под заказ.

    :param listing: Карточка объявления.
    :returns: True, если продавец заявляет максимальную комплектацию.
    """
    description = listing.description_original
    for text in (description, trim_name(listing)):
        for part in re.split(r"[.!?;\n]", text):
            if _NEGATIVE.search(part) or re.search(
                r"\b(?:друг\w*|люб\w*)\s+комплектаци", part, re.I
            ):
                continue
            if _MAXIMUM.search(part) or trim_key(part) in _DESCRIPTIVE:
                return True
        # Извлеченное из отрицания название не должно отменять контекст исходной фразы.
        if _MAXIMUM.search(description):
            return False
    return False


def has_factory_name(listing: CarListing) -> bool:
    """Отличает название конкретной комплектации от рекламной формулировки.

    :param listing: Карточка объявления.
    :returns: True, если есть заводское название.
    """
    name = trim_name(listing)
    if camry_generation(listing) and _CAMRY_BODY.fullmatch(name):
        return False
    return bool(name and trim_key(name) not in _DESCRIPTIVE and not _MAXIMUM.search(name))


@dataclass(frozen=True)
class TrimEquipment:
    """Хранит название и штатные опции одной верхней версии из каталога.

    :ivar name: Название комплектации.
    :ivar features: Опции для печати в КП.
    """

    name: str
    features: tuple[str, ...]


# Штатные опции https://www.drom.ru/catalog/toyota/camry/562358/ .
# Дополнительное оборудование, в частности опционная JBL, в перечень не входит.
_CAMRY_HG = TrimEquipment(
    "HG Premium (Китай)",
    (
        "Вентиляция задних сидений",
        "Сиденья с функцией массажа",
        "Проекционный дисплей",
        "Вентиляция передних сидений",
        "Электроподогрев задних сидений",
        "Электроподогрев передних сидений",
        "Адаптивный круиз-контроль (ACCS)",
        "Климат-контроль",
        "Беспроводное зарядное устройство QI",
    ),
)


def camry_reference(listing: CarListing, scope: TrimScope | None) -> TrimEquipment | None:
    """Разрешает сравнение с китайской HG без вывода о рынке конкретной машины.

    :param listing: Карточка объявления.
    :param scope: Область действия операции.
    :returns: Состав комплектации, если есть, иначе None.
    """
    if scope:
        return _CAMRY_HG if known_trim_table(scope) else None
    if (
        camry_generation(listing) == "XV80"
        and listing.year == 2026
        and listing.fuel_type == "hybrid"
        and abs((engine_volume(listing) or 0) - 2000) <= 50
        and any(restyling_from_label(label) for label in generation_labels(listing))
    ):
        return _CAMRY_HG
    return None


_ALIASES = {
    "Сиденья с функцией массажа": r"массаж\w*\s+(?:(?:передн|задн)\w*\s+)?(?:сиден|крес)\w*",
    "Проекционный дисплей": r"проекционн\w* диспле\w*|hud",
    "Адаптивный круиз-контроль (ACCS)": r"адаптивн\w* круиз контроль|accs",
    "Беспроводное зарядное устройство QI": r"беспроводн\w* зарядк\w*",
}


def matching_options(listing: CarListing, reference: TrimEquipment) -> list[str]:
    """Сверяет названные продавцом опции с одной комплектацией, без подсчёта отсутствующих.

    :param listing: Карточка объявления.
    :param reference: Эталон для сравнения.
    :returns: Совпадающие опции.
    """
    text = "\n".join([listing.description_original, *listing.equipment])
    fragments = [
        re.sub(r"[\W_]+", " ", part.casefold()).strip()
        for part in re.split(r"[.!?;\n]", text)
        if not _NEGATIVE.search(part)
    ]
    matches = []
    for option in reference.features:
        normalized = re.sub(r"[\W_]+", " ", option.casefold()).strip()
        pattern = _ALIASES.get(option, re.escape(normalized))
        if normalized and any(re.search(rf"\b(?:{pattern})\b", part) for part in fragments):
            matches.append(option)
    return matches
