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


def _restyling_value(marker: re.Match[str]) -> Restyling:
    """Возвращает номер рестайлинга или отмечает наличие без номера."""
    number = marker["after"] or marker["before"]
    return int(number) if number else "any"


def restyling_from_label(label: str) -> Restyling | None:
    """Распознаёт рестайлинг в заголовке объявления или поле поколения."""
    marker = _RESTYLING_MARKER.search(label)
    return _restyling_value(marker) if marker else None


def split_model_restyling(model: str) -> tuple[str, Restyling | None]:
    """Отделяет обозначение рестайлинга в конце названия модели."""
    label = model.strip().rstrip(".")
    for marker in _RESTYLING_MARKER.finditer(label):
        if marker.end() == len(label):
            family = re.sub(
                r"[\s,-]+(?:новый|последний)\s*$", "", label[: marker.start()], flags=re.I
            )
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


def matches_transmission(requested: str, actual: str | None) -> bool:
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
    "mercedes_benz": "Mercedes-Benz",
    "mercedes benz": "Mercedes-Benz",
    "мерседес": "Mercedes-Benz",
    "мерседес-бенц": "Mercedes-Benz",
    "мерседес бенц": "Mercedes-Benz",
    "toyota": "Toyota",
    "tyouta": "Toyota",
    "тойота": "Toyota",
    "тоёта": "Toyota",
    "hyundai": "Hyundai",
    "kia": "Kia",
    "audi": "Audi",
    "ауди": "Audi",
    "аудио": "Audi",
    "volkswagen": "Volkswagen",
    "фольксваген": "Volkswagen",
    "фольцваген": "Volkswagen",
    "vw": "Volkswagen",
    "ford": "Ford",
    "форд": "Ford",
    "bentley": "Bentley",
    "бентли": "Bentley",
    "rolls-royce": "Rolls-Royce",
    "rolls royce": "Rolls-Royce",
    "rolls_royce": "Rolls-Royce",
    "роллс-ройс": "Rolls-Royce",
    "роллс ройс": "Rolls-Royce",
    "ferrari": "Ferrari",
    "феррари": "Ferrari",
    "byd": "BYD",
    "lexus": "Lexus",
    "лексус": "Lexus",
    "zeekr": "Zeekr",
    "зикр": "Zeekr",
    "зикер": "Zeekr",
    "porsche": "Porsche",
    "порше": "Porsche",
    "aston martin": "Aston Martin",
    "aston_martin": "Aston Martin",
    "aston-martin": "Aston Martin",
    "астон мартин": "Aston Martin",
    "астон-мартин": "Aston Martin",
    "mitsubishi": "Mitsubishi",
    "митсубиси": "Mitsubishi",
    "мицубиси": "Mitsubishi",
    "мицубиши": "Mitsubishi",
    "land rover": "Land Rover",
    "great wall": "Great Wall",
    "alfa romeo": "Alfa Romeo",
}

_MODEL_ALIASES = {
    "Aston Martin": {"дбх": "dbx", "ванквиш": "vanquish"},
    "Audi": {
        "a4allroadquattro": "a4allroad",
        "a6allroadquattro": "a6allroad",
    },
    "Bentley": {"бентайга": "bentayga", "бентейга": "bentayga"},
    "Ferrari": {"пуросангве": "purosangue", "рома": "roma"},
    "Ford": {"ф150": "f150", "фокус": "focus", "мустанг": "mustang"},
    "Mercedes-Benz": {"гелик": "g"},
    "Mitsubishi": {
        "аутлендер": "outlander",
        "мираждинго": "dingo",
        "miragedingo": "dingo",
        "паджеро": "pajero",
        "паджероспорт": "pajerosport",
        "лансер": "lancer",
    },
    "Porsche": {
        "cayennecoupé": "cayennecoupe",
        "cayenneкупе": "cayennecoupe",
        "кайен": "cayenne",
        "кайенкупе": "cayennecoupe",
        "макан": "macan",
        "панамера": "panamera",
        "тайкан": "taycan",
    },
    "Rolls-Royce": {
        "куллинан": "cullinan",
        "каллинан": "cullinan",
        "фантом": "phantom",
        "гост": "ghost",
        "спектр": "spectre",
    },
    "Toyota": {
        "камри": "camry",
        "кэмри": "camry",
        "королла": "corolla",
        "рав4": "rav4",
        "хайлюкс": "hilux",
        "хайлендер": "highlander",
        "лендкрузер": "landcruiser",
        "лендкрузерпрадо": "landcruiserprado",
    },
    "Volkswagen": {
        "гольф": "golf",
        "джетта": "jetta",
        "пассат": "passat",
        "поло": "polo",
        "тигуан": "tiguan",
        "туарег": "touareg",
    },
    "Zeekr": {"икс": "x", "микс": "mix", "х": "x"},
}
_LEXUS_VARIANT = re.compile(
    r"(ct|es|gs|gx|hs|is|lc|lm|ls|lx|nx|rc|rx|rz|sc|tx|ux)\d{3}(?:h(?:l|\+)?|[cdelt])?"
)
_LEXUS_RUSSIAN = {"рх": "rx", "нх": "nx", "лх": "lx", "гх": "gx"}
_MERCEDES_CLASS_LETTERS = str.maketrans("авесм", "abecm")
_FERRARI_FAMILIES = {
    "296gtb": "296",
    "296gts": "296",
    "296speciale": "296",
    "458italia": "458",
    "458spider": "458",
    "458speciale": "458",
    "488gtb": "488",
    "488spider": "488",
    "488pista": "488",
    "575mmaranello": "575m",
    "599gtbfiorano": "599",
    "599gto": "599",
    "612scaglietti": "612",
    "812gts": "812",
    "812superfast": "812",
    "f8spider": "f8",
    "f8tributo": "f8",
    "f12berlinetta": "f12",
    "sf90stradale": "sf90",
    "sf90spider": "sf90",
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


def model_comparison_key(brand: str | None, model: str) -> str:
    """Убирает различия в написании модели с учётом марки."""
    brand = normalize_brand(brand)
    key = re.sub(r"[\s_\-‑–]+", "", model.casefold())
    if brand == "BMW":
        key = re.sub(r"^(?:bmw)?([1-8])(?:er|series|серии|серия)?$", r"\1series", key)
        key = re.sub(r"^([1-8])(?:series|серии|серия)", r"\1series", key)
        key = re.sub(r"^(?:х|икс)(?=\d$)", "x", key)
    elif brand == "Mercedes-Benz":
        key = re.sub(
            r"^[авесм](?=класс|class|klasse|klass|$)",
            lambda match: match[0].translate(_MERCEDES_CLASS_LETTERS),
            key,
        )
        key = re.sub(r"^([a-z]{1,3})(?:class|klasse|klass|класс)(?=amg$|$)", r"\1", key)
        key = re.sub(r"^(gl[ce])(?:coupé|купе)$", r"\1coupe", key)
    elif brand == "Audi":
        key = re.sub(r"^(?:ку|кью)(?=\d)", "q", key)
        key = re.sub(r"^а(?=\d)", "a", key)
    elif brand == "Zeekr":
        key = re.sub(r"(?<=\d)(?:х|икс)$", "x", key)
    elif brand == "Lexus":
        key = _LEXUS_RUSSIAN.get(key[:2], key[:2]) + key[2:]
    elif brand == "Mitsubishi":
        key = re.sub(r"^delicad:([235])$", r"delicad\1", key)
    elif brand == "Volkswagen":
        key = re.sub(r"^id\.(?=\d$)", "id", key)
    return _MODEL_ALIASES.get(brand or "", {}).get(key, key)


def lexus_model_family(model_key: str) -> str | None:
    """Возвращает семейство индекса Lexus, например RX для RX 350h."""
    variant = _LEXUS_VARIANT.fullmatch(model_key)
    return variant[1] if variant else None


def ferrari_model_family(model_key: str) -> str | None:
    """Возвращает семейство Ferrari, объединяющее несколько версий в выдаче."""
    return _FERRARI_FAMILIES.get(model_key)


def lexus_search_variant(model: str, modification: str | None) -> str | None:
    """Распознаёт индекс Lexus, переданный отдельно от семейства."""
    if not modification:
        return None
    family = model_comparison_key("Lexus", model)
    combined = model_comparison_key("Lexus", f"{model} {modification}")
    return combined if lexus_model_family(combined) == family else None


def matches_model_name(brand: str | None, wanted: str, actual: str, title: str = "") -> bool:
    """Сверяет названия модели и подтверждает указанный индекс по заголовку."""
    brand = normalize_brand(brand)
    expected = model_comparison_key(brand, wanted)
    found = model_comparison_key(brand, actual)
    if brand == "Ferrari":
        found_family = ferrari_model_family(found)
        if expected == found_family:
            return True
        family = ferrari_model_family(expected)
        if family and family in (found, found_family):
            # Авто.ру может использовать сегмент одной версии для всего семейства.
            stated = next(
                (
                    variant
                    for variant, group in _FERRARI_FAMILIES.items()
                    if group == family
                    and re.search(
                        rf"(?<!\w){family}[\s_-]*{variant.removeprefix(family)}(?!\w)",
                        title,
                        re.IGNORECASE,
                    )
                ),
                found,
            )
            return expected == stated
    if expected == found:
        return True
    # Авто.ру хранит AMG-версию G-Class в отдельном семействе G-Class AMG.
    if brand == "Mercedes-Benz" and (expected, found) == ("g", "gamg"):
        return True
    if brand == "Volkswagen" and (expected, found) == ("teramontpro", "teramont"):
        return bool(re.search(r"\bteramont\s+pro\b", title, re.IGNORECASE))
    if brand == "Lexus":
        if expected == lexus_model_family(found):
            return True
        if found == lexus_model_family(expected):
            suffix = re.escape(expected[len(found) :])
            return bool(
                re.search(
                    rf"(?<!\w){found}[\s-]*(?:[ivx]+\s+)?{suffix}(?![\w+])",
                    title,
                    re.IGNORECASE,
                )
            )
    if brand == "Porsche" and (expected, found) == ("cayennecoupe", "cayenne"):
        return bool(re.search(r"\b(?:coupe|coupé|купе)\b", title, re.IGNORECASE))
    return False
