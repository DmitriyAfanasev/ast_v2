"""Shared listing/filter vocabulary; unknown values stay visible, never guessed."""

import re
from typing import Literal

type Restyling = Literal["any"] | int

_RESTYLING_MARKER = re.compile(
    r"(?<!\w)(?:(?P<before>[1-9])(?:[-‑–]?(?:й|ый|ой))?\s+)?"
    r"(?:рестайлинг|ристайлинг|ристалинг|ресталинг|рестайл|рест|фейслифт(?:инг)?|facelift)\b"
    r"(?:(?:\s*[-–:]\s*|\s+)(?P<after>[1-9])(?:[-‑–]?(?:й|ый|ой))?(?!\w))?",
    re.IGNORECASE,
)


def _restyling_value(
    marker: re.Match[str],
) -> Restyling:
    """Возвращает номер рестайлинга или отмечает наличие без номера."""
    number = marker["after"] or marker["before"]
    return int(number) if number else "any"


def restyling_from_label(
    label: str,
) -> Restyling | None:
    """Распознаёт рестайлинг в заголовке объявления или поле поколения."""
    marker = _RESTYLING_MARKER.search(label)
    return _restyling_value(marker) if marker else None


def split_model_restyling(
    model: str,
) -> tuple[str, Restyling | None]:
    """Отделяет обозначение рестайлинга в конце названия модели."""
    label = model.strip().rstrip(".")
    for marker in _RESTYLING_MARKER.finditer(label):
        if marker.end() == len(label):
            family = re.sub(r"[\s,-]+(?:новый|последний)\s*$", "", label[:marker.start()], flags=re.I)
            family = family.rstrip(" ,-")
            if family:
                return family, _restyling_value(marker)
    return model, None

COLORS = {
    "black": ("black", "schwarz", "черный", "чёрный", "검정", "검정색", "검은색", "블랙", "흑색"),
    "white": ("white", "weiss", "weiß", "белый", "흰색", "화이트", "백색"),
    "grey": ("grey", "gray", "grau", "серый", "회색", "그레이"),
    "silver": ("silver", "silber", "серебристый", "серебро", "은색", "실버"),
    "blue": ("blue", "blau", "синий", "голубой", "파란색", "청색", "블루"),
    "red": ("red", "rot", "красный", "빨간색", "적색", "레드"),
    "green": ("green", "grün", "gruen", "зеленый", "зелёный", "녹색", "초록색"),
    "brown": ("brown", "braun", "коричневый", "갈색", "브라운"),
    "beige": ("beige", "бежевый", "베이지", "베이지색"),
    "yellow": ("yellow", "gelb", "желтый", "жёлтый", "노란색", "황색"),
    "orange": ("orange", "оранжевый", "주황색"),
}
FUELS = {
    "diesel": ("diesel", "дизель", "дизельный", "경유", "디젤"),
    "petrol": ("petrol", "gasoline", "benzin", "бензин", "бензиновый", "휘발유", "가솔린"),
    "electric": ("electric", "electricity", "elektro", "электро", "электрический", "전기"),
    "hybrid": ("hybrid", "гибрид", "하이브리드"),
    "lpg": ("lpg", "газ", "autogas", "엘피지"),
}
TRANSMISSIONS = {
    "automatic": (
        "automatic",
        "automatic_gear",
        "automatik",
        "автомат",
        "автоматическая",
        "акпп",
        "자동",
        "오토",
    ),
    "manual": ("manual", "manual_gear", "schaltgetriebe", "механика", "мкпп", "수동"),
    "cvt": ("cvt", "вариатор", "무단변속기"),
    "robot": (
        "robot",
        "робот",
        "роботизированный",
        "роботизированная",
        "роботизированное",
        "роботизированной",
        "роботизированную",
        "роботизированным",
        "роботизированного",
        "роботизированная коробка",
        "роботизированная коробка передач",
        "роботизированная кпп",
        "dct",
        "dsg",
        "doppelkupplungsgetriebe",
    ),
}
DRIVES = {
    "full": ("full", "полный", "полный привод", "4wd", "awd", "4x4"),
    "front": ("front", "передний", "передний привод", "fwd"),
    "rear": ("rear", "задний", "задний привод", "rwd"),
}
TABLES = {
    "color": COLORS,
    "fuel_type": FUELS,
    "transmission": TRANSMISSIONS,
    "drive": DRIVES,
}


def matches_transmission(
    requested: str,
    actual: str | None,
) -> bool:
    """Сопоставляет автоматическую группу и конкретные типы коробок передач."""
    if actual is None:
        return False
    wanted = normalize_taxonomy("transmission", requested)
    found = normalize_taxonomy("transmission", actual)
    if wanted == "automatic":
        return found in {"automatic", "robot", "cvt"}
    return wanted == found


def color_alternatives(value: str | None) -> list[str]:
    """Нормализует перечисленные варианты цвета, сохраняя порядок без повторов."""
    if not value:
        return []
    parts = re.split(r"\s*(?:,|;|/|\bили\b|\bлибо\b|\bor\b)\s*", value.casefold())
    return list(
        dict.fromkeys(
            color
            for part in parts
            if part and (color := normalize_taxonomy("color", part)) is not None
        )
    )


BRANDS = {
    "bmw": "BMW",
    "бмв": "BMW",
    "비엠더블유": "BMW",
    "벤츠": "Mercedes-Benz",
    "mercedes": "Mercedes-Benz",
    "mercedes-benz": "Mercedes-Benz",
    "toyota": "Toyota",
    "hyundai": "Hyundai",
    "kia": "Kia",
    "audi": "Audi",
    "volkswagen": "Volkswagen",
    "ford": "Ford",
    "byd": "BYD",
    "lexus": "Lexus",
    "land rover": "Land Rover",
    "great wall": "Great Wall",
    "alfa romeo": "Alfa Romeo",
}


def normalize_taxonomy(field: str, value: str | None) -> str | None:
    """Приводит значение поля к каноническому виду или None."""
    if value is None:
        return None
    token = " ".join(value.split()).casefold()
    for canonical, variants in TABLES[field].items():
        if token in variants:
            return canonical
    return token


def normalize_brand(value: str | None) -> str | None:
    """Нормализует марку автомобиля."""
    if value is None:
        return None
    value = " ".join(value.split())
    return BRANDS.get(value.casefold(), value)


def split_brand_model(value: str) -> tuple[str, str | None]:
    """Разделяет слитную строку марки и модели."""
    value = " ".join(value.split())
    for label in sorted(BRANDS, key=len, reverse=True):
        if value.casefold().startswith(label + " "):
            return BRANDS[label], value[len(label) :].strip()
    return BRANDS.get(value.casefold(), value), None


def normalize_model(value: str | None) -> str | None:
    """Нормализует модель автомобиля."""
    if value is None:
        return None
    value = " ".join(value.split())
    if value.replace(" ", "").casefold() in {"ct", "ct200h"}:
        return "CT"
    if re.fullmatch(r"[a-zA-Z]{1,3}\s?\d{1,3}[a-zA-Z]?", value):
        return value.replace(" ", "").upper()
    return value
