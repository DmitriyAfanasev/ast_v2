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
    """Возвращает номер рестайлинга или отмечает наличие без номера.

    :param marker: Признак для распознавания.
    :returns: Обозначение рестайлинга.
    """
    number = marker["after"] or marker["before"]
    return int(number) if number else "any"


def restyling_from_label(label: str) -> Restyling | None:
    """Распознаёт рестайлинг в заголовке объявления или поле поколения.

    :param label: Подпись для отображения.
    :returns: Признак рестайлинга из названия, если есть, иначе None.
    """
    marker = _RESTYLING_MARKER.search(label)
    return _restyling_value(marker) if marker else None


def split_model_restyling(model: str) -> tuple[str, Restyling | None]:
    """Отделяет обозначение рестайлинга в конце названия модели.

    :param model: Модель автомобиля.
    :returns: Модель и уточнение рестайлинга, если оно есть.
    """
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
    "purple": ("purple", "violet", "фиолетовый"),
    "pink": ("pink", "розовый"),
    "gold": ("gold", "golden", "золотой", "золотистый"),
    "turquoise": ("turquoise", "бирюзовый"),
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


_ALTERNATIVE_SEPARATOR = re.compile(r"\s*(?:,|;|/|\bили\b|\bлибо\b|\bor\b)\s*")


def transmission_choices(value: str) -> frozenset[str]:
    """Распознаёт явно перечисленные коробки, не отбрасывая неизвестные ограничения.

    :param value: Обозначение из заявки или сохранённого фильтра.
    :returns: Набор типов или пустое множество для одиночного либо неясного требования.
    """
    parts = _ALTERNATIVE_SEPARATOR.split(value.casefold())
    if len(parts) < 2:
        return frozenset()
    choices: set[str] = set()
    for part in parts:
        gear = normalize_taxonomy("transmission", part)
        if gear is None or gear not in TRANSMISSIONS:
            return frozenset()
        choices.add(gear)
    return frozenset(choices)


def matches_transmission(requested: str, actual: str | None) -> bool:
    """Сопоставляет автоматическую группу и конкретные типы коробок передач.

    :param requested: Требование из заявки.
    :param actual: Фактически обнаруженное значение.
    :returns: True, если коробка передач подходит.
    """
    if actual is None:
        return False
    found = normalize_taxonomy("transmission", actual)
    if choices := transmission_choices(requested):
        return found in choices
    wanted = normalize_taxonomy("transmission", requested)
    if wanted == "automatic":
        return found in {"automatic", "robot", "cvt"}
    return wanted == found


def color_alternatives(value: str | None) -> list[str]:
    """Нормализует перечисленные варианты цвета, сохраняя порядок без повторов.

    :param value: Исходное значение для проверки.
    :returns: Альтернативные названия цвета.
    """
    if not value:
        return []
    parts = _ALTERNATIVE_SEPARATOR.split(value.casefold())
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
    "мерс": "Mercedes-Benz",
    "мб": "Mercedes-Benz",
    "mb": "Mercedes-Benz",
    "мерседес-бенз": "Mercedes-Benz",
    "мерседес бенз": "Mercedes-Benz",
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
    "alfa_romeo": "Alfa Romeo",
    "альфа ромео": "Alfa Romeo",
    "бид": "BYD",
    "биайди": "BYD",
    "cadillac": "Cadillac",
    "кадиллак": "Cadillac",
    "changan": "Changan",
    "чанган": "Changan",
    "чангань": "Changan",
    "chery": "Chery",
    "чери": "Chery",
    "черри": "Chery",
    "chevrolet": "Chevrolet",
    "шевроле": "Chevrolet",
    "exeed": "Exeed",
    "эксид": "Exeed",
    "чериэксид": "Exeed",
    "cheryexeed": "Exeed",
    "gac": "GAC",
    "гак": "GAC",
    "geely": "Geely",
    "джили": "Geely",
    "genesis": "Genesis",
    "генезис": "Genesis",
    "дженезис": "Genesis",
    "great_wall": "Great Wall",
    "грейт волл": "Great Wall",
    "грейт вол": "Great Wall",
    "haval": "Haval",
    "хавал": "Haval",
    "хавейл": "Haval",
    "хавэйл": "Haval",
    "honda": "Honda",
    "хонда": "Honda",
    "хендай": "Hyundai",
    "хёндай": "Hyundai",
    "хенде": "Hyundai",
    "хёндэ": "Hyundai",
    "хендэ": "Hyundai",
    "хундай": "Hyundai",
    "infiniti": "Infiniti",
    "инфинити": "Infiniti",
    "jaecoo": "Jaecoo",
    "джейку": "Jaecoo",
    "джейко": "Jaecoo",
    "jetour": "Jetour",
    "джетур": "Jetour",
    "киа": "Kia",
    "кия": "Kia",
    "land_rover": "Land Rover",
    "ленд ровер": "Land Rover",
    "лэнд ровер": "Land Rover",
    "лендровер": "Land Rover",
    "land-rover": "Land Rover",
    "li auto": "Li Auto",
    "lixiang": "Li Auto",
    "лисян": "Li Auto",
    "лисян авто": "Li Auto",
    "ли авто": "Li Auto",
    "ли": "Li Auto",
    "li": "Li Auto",
    "li xiang": "Li Auto",
    "liauto": "Li Auto",
    "mazda": "Mazda",
    "мазда": "Mazda",
    "nissan": "Nissan",
    "ниссан": "Nissan",
    "нисан": "Nissan",
    "omoda": "Omoda",
    "омода": "Omoda",
    "renault": "Renault",
    "рено": "Renault",
    "skoda": "Skoda",
    "шкода": "Skoda",
    "škoda": "Skoda",
    "subaru": "Subaru",
    "субару": "Subaru",
    "suzuki": "Suzuki",
    "сузуки": "Suzuki",
    "tank": "Tank",
    "танк": "Tank",
    "tesla": "Tesla",
    "тесла": "Tesla",
    "уаз": "УАЗ",
    "uaz": "УАЗ",
    "lada": "Lada",
    "vaz": "Lada",
    "лада": "Lada",
    "ваз": "Lada",
    "lada (ваз)": "Lada",
    "лада (ваз)": "Lada",
    "volvo": "Volvo",
    "вольво": "Volvo",
    "voyah": "Voyah",
    "воя": "Voyah",
    "воях": "Voyah",
    "acura": "Acura",
    "акура": "Acura",
    "aito": "Aito",
    "айто": "Aito",
    "aito wenjie": "Aito",
    "aurus": "Aurus",
    "аурус": "Aurus",
    "avatr": "Avatr",
    "аватр": "Avatr",
    "аватар": "Avatr",
    "deepal": "Deepal",
    "дипал": "Deepal",
    "denza": "Denza",
    "денза": "Denza",
    "esteo": "Esteo",
    "эстео": "Esteo",
    "hongqi": "Hongqi",
    "хончи": "Hongqi",
    "хонци": "Hongqi",
    "хонгчи": "Hongqi",
    "jaguar": "Jaguar",
    "ягуар": "Jaguar",
    "lamborghini": "Lamborghini",
    "ламборгини": "Lamborghini",
    "ламборджини": "Lamborghini",
    "lincoln": "Lincoln",
    "линкольн": "Lincoln",
    "lotus": "Lotus",
    "лотус": "Lotus",
    "lynk & co": "Lynk & Co",
    "lynk_co": "Lynk & Co",
    "lynk and co": "Lynk & Co",
    "lynk&co": "Lynk & Co",
    "lynk_and_co": "Lynk & Co",
    "lynk co": "Lynk & Co",
    "линк энд ко": "Lynk & Co",
    "maserati": "Maserati",
    "мазерати": "Maserati",
    "mini": "MINI",
    "мини": "MINI",
    "nio": "NIO",
    "нио": "NIO",
    "polestar": "Polestar",
    "полестар": "Polestar",
    "rox": "ROX",
    "рокс": "ROX",
    "seres": "Seres",
    "серес": "Seres",
    "wey": "WEY",
    "вей": "WEY",
    "вэй": "WEY",
    "xiaomi": "Xiaomi",
    "сяоми": "Xiaomi",
    "ксиаоми": "Xiaomi",
    "xpeng": "XPeng",
    "икспенг": "XPeng",
    "экспенг": "XPeng",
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
    "GAC": {"trumpchigs3": "gs3", "trumpchim8": "m8"},
    "Geely": {
        "атлас": "atlas",
        "атласпро": "atlaspro",
        "атласpro": "atlaspro",
        "atlasпро": "atlaspro",
        "кулрей": "coolray",
        "sx11": "coolray",
        "ex7": "emgrandx7",
        "монжаро": "monjaro",
        "тугелла": "tugella",
    },
    "Great Wall": {"hover2005": "hover"},
    "Haval": {"джолион": "jolion", "джоллион": "jolion", "дарго": "dargo"},
    "Honda": {"stepwagon": "stepwgn", "срв": "crv", "цивик": "civic", "аккорд": "accord"},
    "Hyundai": {
        "солярис": "solaris",
        "крета": "creta",
        "сантафе": "santafe",
        "туссан": "tucson",
        "туксон": "tucson",
        "тусон": "tucson",
        "палисад": "palisade",
        "соната": "sonata",
        "h1starex": "h1",
    },
    "Jetour": {"dasheng": "dashing", "x70+": "x70plus", "x90+": "x90plus"},
    "Kia": {
        "рио": "rio",
        "сид": "ceed",
        "cee'd": "ceed",
        "cee~d": "ceed",
        "спортейдж": "sportage",
        "спортаж": "sportage",
        "соренто": "sorento",
        "селтос": "seltos",
        "к5": "k5",
        "карнивал": "carnival",
    },
    "Lada": {
        "веста": "vesta",
        "вестаспорт": "vestasport",
        "гранта": "granta",
        "грантакросс": "grantacross",
        "калина": "kalina",
        "ларгус": "largus",
        "ларгускросс": "larguscross",
        "приора": "priora",
        "2170": "priora",
        "нива": "niva",
        "ниватревел": "nivatravel",
        "нивалегенд": "nivalegend",
        "искра": "iskra",
    },
    "Land Rover": {
        "evoque": "rangeroverevoque",
        "ренджровер": "rangerover",
        "ренджроверспорт": "rangeroversport",
        "рейнджровер": "rangerover",
        "рейнджроверспорт": "rangeroversport",
        "ренджроверэвок": "rangeroverevoque",
        "ренджровервелар": "rangerovervelar",
        "дискавери": "discovery",
        "дефендер": "defender",
    },
    "Jaguar": {"фпейс": "fpace", "ефпейс": "fpace", "ипейс": "ipace"},
    "Lamborghini": {"урус": "urus", "huracán": "huracan"},
    "Maserati": {"леванте": "levante", "грекале": "grecale"},
    "Mercedes-Benz": {
        "гелик": "g",
        "геликamg": "gamg",
        "гелендваген": "g",
        "гелентваген": "g",
        "gwagen": "g",
        "gwagon": "g",
        "geländewagen": "g",
        "gelandewagen": "g",
        "вито": "vito",
        "виано": "viano",
        "ванео": "vaneo",
        "метрис": "metris",
        "маркополо": "marcopolo",
        "цитан": "citan",
        "ml": "m",
        "мл": "m",
        "w201": "190",
        "190(w201)": "190",
        "190w201": "190",
        "w187": "220(w187)",
        "slr": "slrmclaren",
        "maybachg650": "maybachg650landaulet",
        "glsmaybach": "maybachgls",
    },
    "MINI": {"кантримен": "countryman", "кантримэн": "countryman", "клабмен": "clubman"},
    "Mitsubishi": {
        "аутлендер": "outlander",
        "мираждинго": "dingo",
        "miragedingo": "dingo",
        "паджеро": "pajero",
        "паджероспорт": "pajerosport",
        "лансер": "lancer",
    },
    "Nissan": {"кашкай": "qashqai", "икстрейл": "xtrail", "патрол": "patrol", "жук": "juke"},
    "Porsche": {
        "cayennecoupé": "cayennecoupe",
        "cayenneкупе": "cayennecoupe",
        "кайен": "cayenne",
        "кайенкупе": "cayennecoupe",
        "макан": "macan",
        "панамера": "panamera",
        "тайкан": "taycan",
    },
    "Renault": {"логан": "logan", "дастер": "duster", "каптюр": "kaptur", "сандеро": "sandero"},
    "Rolls-Royce": {
        "куллинан": "cullinan",
        "каллинан": "cullinan",
        "фантом": "phantom",
        "гост": "ghost",
        "спектр": "spectre",
    },
    "Skoda": {
        "кодиак": "kodiaq",
        "кодьяк": "kodiaq",
        "карок": "karoq",
        "октавия": "octavia",
        "рапид": "rapid",
        "суперб": "superb",
    },
    "Subaru": {"b9tribeca": "tribeca", "форестер": "forester", "аутбек": "outback"},
    "Toyota": {
        "камри": "camry",
        "кэмри": "camry",
        "королла": "corolla",
        "рав4": "rav4",
        "хайлюкс": "hilux",
        "хайлендер": "highlander",
        "лендкрузер": "landcruiser",
        "лендкрузер300": "landcruiser300",
        "ландкрузер300": "landcruiser300",
        "lc300": "landcruiser300",
        "лк300": "landcruiser300",
        "landcruiserj300": "landcruiser300",
        "landcruiser300series": "landcruiser300",
        "лендкрузерпрадо": "landcruiserprado",
    },
    "Volkswagen": {
        "гольф": "golf",
        "джетта": "jetta",
        "пассат": "passat",
        "поло": "polo",
        "талагон": "talagon",
        "таос": "taos",
        "туарег": "touareg",
    },
    "Voyah": {
        "dreamer": "dream",
        "dreamer9": "dream9",
        "фри": "free",
        "дрим": "dream",
        "free+": "freeplus",
        "фри+": "freeplus",
        "фриплюс": "freeplus",
        "taishanl9": "taishan",
    },
    "УАЗ": {"patriot": "патриот", "pickup": "пикап", "hunter": "хантер"},
    "Zeekr": {"икс": "x", "микс": "mix", "х": "x"},
}
_LEXUS_VARIANT = re.compile(
    r"(ct|es|gs|gx|hs|is|lc|lm|ls|lx|nx|rc|rx|rz|sc|tx|ux)\d{3}(?:h(?:l|\+)?|[cdelt])?"
)
_LEXUS_RUSSIAN = {"рх": "rx", "нх": "nx", "лх": "lx", "гх": "gx"}
_MERCEDES_NAMES = {
    "глс": "gls",
    "гле": "gle",
    "глц": "glc",
    "глк": "glk",
    "гла": "gla",
    "глб": "glb",
    "гл": "gl",
    "г": "g",
    "эс": "s",
    "ви": "v",
    "цлс": "cls",
    "цла": "cla",
    "цлк": "clk",
    "цл": "cl",
    "слк": "slk",
    "сл": "sl",
}
_MERCEDES_RUSSIAN = re.compile(
    r"^(" + "|".join(_MERCEDES_NAMES) + r")(?=класс|class|klasse|klass|coupe|amg|$)"
)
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
    """Приводит значение поля к каноническому виду или None.

    :param field: Имя проверяемого поля.
    :param value: Исходное значение для проверки.
    :returns: Нормализованное обозначение, если есть, иначе None.
    """
    if value is None:
        return None
    token = " ".join(value.split()).casefold()
    for canonical, variants in TABLES[field].items():
        if token in variants:
            return canonical
    return token


def _brand_spacing(value: str) -> str:
    """Убирает лишние пробелы вокруг дефиса в составном названии Mercedes-Benz.

    :param value: Исходное значение для проверки.
    :returns: Название с исправленными пробелами.
    """
    return re.sub(
        r"^(mercedes|мерседес)\s*[-‑–]\s*(benz|бенц|бенз)\b",
        r"\1-\2",
        " ".join(value.split()),
        flags=re.I,
    )


def normalize_brand(value: str | None) -> str | None:
    """Нормализует марку автомобиля.

    :param value: Исходное значение для проверки.
    :returns: Название марки, если есть, иначе None.
    """
    if value is None:
        return None
    value = _brand_spacing(value)
    return BRANDS.get(value.casefold(), value)


def split_brand_model(value: str) -> tuple[str, str | None]:
    """Разделяет слитную строку марки и модели.

    :param value: Исходное значение для проверки.
    :returns: Марка и модель, если её удалось выделить.
    """
    value = _brand_spacing(value)
    if brand := BRANDS.get(value.casefold()):
        return brand, None
    for label in sorted(BRANDS, key=len, reverse=True):
        if value.casefold().startswith(label + " "):
            return BRANDS[label], value[len(label) :].strip()
    return value, None


def normalize_model(value: str | None) -> str | None:
    """Нормализует модель автомобиля.

    :param value: Исходное значение для проверки.
    :returns: Название модели, если есть, иначе None.
    """
    if value is None:
        return None
    value = " ".join(value.split())
    if value.replace(" ", "").casefold() in {"ct", "ct200h"}:
        return "CT"
    if re.fullmatch(r"[a-zA-Z]{1,3}\s?\d{1,3}[a-zA-Z]?", value):
        return value.replace(" ", "").upper()
    return value


def model_comparison_key(brand: str | None, model: str) -> str:
    """Убирает различия в написании модели с учётом марки.

    :param brand: Марка автомобиля.
    :param model: Модель автомобиля.
    :returns: Ключ сопоставления модели.
    """
    brand = normalize_brand(brand)
    key = re.sub(r"[\s_\-‑–]+", "", model.casefold())
    if brand == "BMW":
        key = re.sub(r"^(?:bmw)?([1-8])(?:er|series|серии|серия)?$", r"\1series", key)
        key = re.sub(r"^([1-8])(?:series|серии|серия)", r"\1series", key)
        key = re.sub(r"^(?:х|икс)(?=\d)", "x", key)
        key = re.sub(r"(?<=\d)м$", "m", key)
    elif brand == "Mercedes-Benz":
        key = key.replace("амг", "amg").replace("купе", "coupe").replace("coupé", "coupe")
        key = key.replace("майбах", "maybach").replace("сув", "suv")
        key = _MERCEDES_RUSSIAN.sub(lambda match: _MERCEDES_NAMES[match[1]], key)
        key = re.sub(r"^(gl[ce])(?:класс|class|klasse|klass)(?=coupe)", r"\1", key)
        key = re.sub(r"^maybach(?:s|эс)(?:класс|class|klasse|klass)?$", "maybachsclass", key)
        key = re.sub(r"^(?:s|эс)(?:класс|class|klasse|klass)?maybach$", "maybachsclass", key)
        key = re.sub(r"^maybachглс$", "maybachgls", key)
        key = re.sub(
            r"^[авесм](?=класс|class|klasse|klass|$)",
            lambda match: match[0].translate(_MERCEDES_CLASS_LETTERS),
            key,
        )
        key = re.sub(r"^([a-z]{1,3})(?:class|klasse|klass|класс)(?=amg$|$)", r"\1", key)
    elif brand == "Audi":
        key = re.sub(r"^(?:ку|кью)(?=\d)", "q", key)
        key = re.sub(r"^а(?=\d)", "a", key)
    elif brand == "Zeekr":
        key = re.sub(r"(?<=\d)(?:х|икс)$", "x", key)
    elif brand == "Lexus":
        key = _LEXUS_RUSSIAN.get(key[:2], key[:2]) + key[2:]
        key = re.sub(r"hplus$", "h+", key)
    elif brand == "Lynk & Co":
        key = re.sub(r"^([1-9])$", r"0\1", key)
    elif brand == "Mitsubishi":
        key = re.sub(r"^delicad:([235])$", r"delicad\1", key)
    elif brand == "Volkswagen":
        key = re.sub(r"^id\.(?=\d)", "id", key)
        key = re.sub(r"^(?:terramont|террамонт|терамонт)", "teramont", key)
        key = re.sub(r"^тигуан", "tiguan", key)
        key = re.sub(r"^тайрон", "tayron", key)
        key = re.sub(r"про$", "pro", key)
        key = re.sub(r"(?:х|икс)$", "x", key)
    elif brand == "Chery":
        key = re.sub(r"^тигг?о", "tiggo", key).replace("про", "pro").replace("макс", "max")
    elif brand == "Mazda":
        key = re.sub(r"^mazda(?=\d$)", "", key)
        key = re.sub(r"^(?:сх|сx|cх|цх)(?=\d)", "cx", key)
    elif brand == "Li Auto":
        key = re.sub(r"^л(?=\d$)", "l", key)
    return _MODEL_ALIASES.get(brand or "", {}).get(key, key)


def lexus_model_family(model_key: str) -> str | None:
    """Возвращает семейство индекса Lexus, например RX для RX 350h.

    :param model_key: Нормализованный ключ модели.
    :returns: Семейство Lexus, если есть, иначе None.
    """
    variant = _LEXUS_VARIANT.fullmatch(model_key)
    return variant[1] if variant else None


def ferrari_model_family(model_key: str) -> str | None:
    """Возвращает семейство Ferrari, объединяющее несколько версий в выдаче.

    :param model_key: Нормализованный ключ модели.
    :returns: Семейство Ferrari, если есть, иначе None.
    """
    return _FERRARI_FAMILIES.get(model_key)


def lexus_search_variant(model: str, modification: str | None) -> str | None:
    """Распознаёт индекс Lexus, переданный отдельно от семейства.

    :param model: Модель автомобиля.
    :param modification: Модификация автомобиля.
    :returns: Поисковый вариант Lexus, если есть, иначе None.
    """
    if not modification:
        return None
    family = model_comparison_key("Lexus", model)
    combined = model_comparison_key("Lexus", f"{model} {modification}")
    return combined if lexus_model_family(combined) == family else None


def matches_model_name(brand: str | None, wanted: str, actual: str, title: str = "") -> bool:
    """Сверяет названия модели и подтверждает указанный индекс по заголовку.

    :param brand: Марка автомобиля.
    :param wanted: Требуемое значение.
    :param actual: Фактически обнаруженное значение.
    :param title: Заголовок для отображения.
    :returns: True, если название модели совпадает.
    """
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
    if brand == "Toyota" and (expected, found) == ("landcruiser", "landcruiser300"):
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
