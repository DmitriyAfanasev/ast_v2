"""Подготовка страниц коммерческого предложения и рендеринг PDF по стандарту АСТ."""

import io
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from bs4 import BeautifulSoup
from jinja2 import Environment, StrictUndefined, select_autoescape
from weasyprint import HTML, default_url_fetcher

from app.documents.pdf import append_company_details
from app.documents.photos import proposal_photo
from app.domain.errors import InvalidDocument
from app.domain.quote_contacts import QuoteContacts
from app.domain.schemas import CarListing
from app.domain.taxonomy import normalize_brand, normalize_taxonomy
from app.quotes.models import QuoteBranding, VehicleInfo
from app.services.leasing_selection import LeasingCandidate
from app.services.photo_review import ReviewedPhotos

STANDARD = Path(__file__).resolve().parents[3] / "vendor" / "ast-kp-standard"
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


def proposal_photos(urls: list[str]) -> list[bytes | None]:
    """Загружает до шести разных фотографий из объявления."""
    images: list[bytes | None] = []
    for url in urls[:16]:
        if (image := proposal_photo([url])) is not None and image not in images:
            images.append(image)
        if len(images) == 6:
            break
    return images


def _is_drive_type(item: str) -> bool:
    """Определяет отдельное указание типа привода, не затрагивая другие опции."""
    return bool(
        re.fullmatch(
            r"\s*(?:(?:полный|передний|задний)\s+привод|привод\s*[:—-]?\s*(?:полный|передний|задний|4wd|awd|fwd|rwd)|4wd|awd|fwd|rwd)\s*",
            item,
            re.IGNORECASE,
        )
    )


def proposal_features(listing: CarListing) -> list[str]:
    """Выбирает до шестнадцати коротких ключевых позиций оснащения для КП."""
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
    """Делает первую букву пункта заглавной, сохраняя написание остальных символов."""
    for index, character in enumerate(value):
        if character.isalpha():
            return value[:index] + character.upper() + value[index + 1 :]
    return value


def display_trim(value: object) -> str:
    """Возвращает название комплектации, исключая счётчик опций."""
    text = " ".join(str(value or "").replace("_", " ").split())
    if re.fullmatch(r"\d+\s+опци(?:я|и|й)", text, re.IGNORECASE):
        return ""
    return text


def display_model(value: str) -> str:
    """Преобразует код модели площадки в название для печати."""
    value = value.strip()
    if re.fullmatch(r"[A-Za-z]{1,3}_\d+[A-Za-z0-9-]*", value):
        value = value.replace("_", "-")
    value = " ".join(value.replace("_", " ").split())
    if re.fullmatch(r"[a-z]+-?\d+[a-z0-9-]*|[a-z]{2}|dbx", value):
        return value.upper()
    return value.title() if value.islower() and "-" not in value else value


def _name_pattern(value: str) -> str:
    """Разрешает в заголовке пробел или дефис между частями кода площадки."""
    return r"[\s-]+".join(re.escape(part) for part in re.split(r"[\s_-]+", value))


def display_vehicle(listing: CarListing) -> VehicleInfo:
    """Берёт написание из заголовка только при совпадении марки и модели с карточкой."""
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
    """Убирает из строки комплектации повтор названия модели на обложке."""
    return re.sub(
        r"^" + re.escape(model) + r"(?=$|[\s,])\s*", "", trim, count=1, flags=re.IGNORECASE
    ).strip(" ,")


def display_color(value: object, photo_color: str | None = None) -> str:
    """Переводит цвет объявления или результат анализа фото в печатную подпись."""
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


def _gallery(images: list[bytes | None]) -> list[bytes]:
    """Собирает обложку и до пяти разных снимков для галереи."""
    if not images or not images[0]:
        raise InvalidDocument("Невозможно создать КП без основного фото автомобиля")
    unique_images = [images[0]]
    for photo in images[1:]:
        if photo is not None and photo not in unique_images:
            unique_images.append(photo)
        if len(unique_images) == 6:
            break
    return unique_images


def _price_fields(total: Decimal, fixed_price: bool) -> tuple[str, str]:
    """Форматирует цену и подписи о НДС для выбранного способа расчёта."""
    if fixed_price:
        rubles, kopecks = f"{total:,.2f}".split(".")
        price = rubles.replace(",", " ")
        if kopecks != "00":
            price += f",{kopecks}"
        price_note = ""
    else:
        price = f"{total:,.0f}".replace(",", " ")
        price_note = "Цена с НДС"
    return price, price_note


def _cover_fields(
    candidate: LeasingCandidate,
    images: list[bytes | None] | None,
    price: str,
    price_note: str,
) -> dict[str, object]:
    """Готовит поля автомобиля и условий предложения для шаблона обложки."""
    listing = candidate.listing
    raw_attributes = listing.extra.get("attributes")
    attributes = raw_attributes if isinstance(raw_attributes, dict) else {}
    interior_colors = (
        display_color(attributes.get(key))
        for key in ("Цвет салона", "Цвет обивки", "Цвет интерьера")
    )
    interior_color = next(filter(None, interior_colors), "")
    body_color = display_color(listing.color)
    if isinstance(images, ReviewedPhotos):
        body_color = display_color(images.verified_body_color or listing.color, images.body_color)
        interior_color = display_color(
            images.verified_interior_color or interior_color,
            images.interior_color,
        )
    drive = str(attributes.get("Привод") or "").strip()
    drive = drive[:1].upper() + drive[1:]
    vehicle = display_vehicle(listing)
    trim = display_trim(listing.extra.get("equipment_display"))
    is_new_without_mileage = (
        listing.mileage_km in (None, 0) and listing.extra.get("vehicle_condition") == "new"
    )
    fuel = {
        "petrol": "Бензин",
        "diesel": "Дизель",
        "hybrid": "Гибрид",
        "electric": "Электро",
    }.get(listing.fuel_type or "", listing.fuel_type or "Не указано")
    data = json.loads((STANDARD / "data" / "quote.example.json").read_text(encoding="utf-8"))
    data.update({key: "—" for key in data})
    data.update(
        {
            "MAKE": vehicle.make,
            "MODEL_MAIN": vehicle.model,
            "MODEL_SUFFIX": "",
            "YEAR": str(listing.year or "—"),
            "MILEAGE": (
                "Новый"
                if is_new_without_mileage
                else f"{listing.mileage_km:,}".replace(",", " ")
                if listing.mileage_km is not None
                else "—"
            ),
            "MILEAGE_UNIT": "км"
            if listing.mileage_km is not None and not is_new_without_mileage
            else "",
            "MILEAGE_STYLE": "mileage-new" if is_new_without_mileage else "",
            "DELIVERY_SHORT": "РФ" if listing.country == "RU" else listing.country,
            "DELIVERY_UNIT": listing.city or "",
            "CLIENT_PRICE": price + " ₽",
            "PRICE_LABEL": "Предварительная",
            "PRICE_INCLUDES": price_note,
            "TRIM": trim,
            "HERO_TRIM": hero_trim(vehicle.model, trim),
            "FUEL_DRIVE": f"{fuel} · {drive}" if drive else fuel,
            "BODY_TYPE": str(attributes.get("Кузов") or "").strip(),
            "INTERIOR_COLOR": interior_color,
            "DRIVE": drive or "Не указан",
            "COLOR": body_color,
            "AVAILABILITY": listing.city or "Не подтверждено",
            "ENGINE_VOLUME": str(listing.engine_volume_cm3 / 1000)
            if listing.engine_volume_cm3
            else str(listing.extra.get("engine_volume_display", "—")).removesuffix(" л"),
            "ENGINE_TYPE": "л",
            "POWER": str(listing.power_hp or "—"),
            "POWER_UNIT": "л.с.",
            "TRANSMISSION": {
                "automatic": "Автомат",
                "manual": "Механика",
                "robot": "Роботизированная",
                "cvt": "Вариатор",
            }.get(listing.transmission or "", listing.transmission or "Не указана"),
            "ENGINE_DESCRIPTION": " · ".join(
                str(value)
                for value in (
                    (
                        f"{listing.engine_volume_cm3 / 1000:g} л"
                        if listing.engine_volume_cm3
                        else listing.extra.get("engine_volume_display")
                    ),
                    fuel if listing.fuel_type else None,
                    f"{listing.power_hp} л.с." if listing.power_hp else None,
                )
                if value
            )
            or "Не указан",
            "BRAND_SUBTITLE": "",
            "QUOTE_ID": "Предварительное",
            "DATE": datetime.now().strftime("%d.%m.%Y"),
            "COMPANY_NAME": "АСТ",
            "PHOTO_CAPTION": "Фото из объявления, принадлежность автомобилю не подтверждена",
        }
    )
    return data


@dataclass(frozen=True)
class ContactPart:
    """Хранит видимый текст и необязательную ссылку для подписи КП."""

    value: str
    href: str | None = None


def _contact_parts(contacts: QuoteContacts | None) -> list[ContactPart]:
    """Собирает имя, номер для звонка и адрес для письма в порядке печати."""
    parts: list[ContactPart] = []
    if contacts is None:
        return parts
    if contacts.manager_name:
        parts.append(ContactPart(contacts.manager_name))
    if contacts.manager_phone:
        number = re.sub(r"[^+0-9]", "", contacts.manager_phone)
        display = contacts.manager_phone
        if match := re.fullmatch(r"(?:\+?7|8)([0-9]{3})([0-9]{3})([0-9]{2})([0-9]{2})", number):
            area, prefix, first, last = match.groups()
            display = f"+7 {area} {prefix}-{first}-{last}"
            number = f"+7{area}{prefix}{first}{last}"
        parts.append(ContactPart(display, f"tel:{number}"))
    if contacts.manager_email:
        email = quote(contacts.manager_email, safe="@")
        parts.append(ContactPart(contacts.manager_email, f"mailto:{email}"))
    return parts


def _cover_template(branding: QuoteBranding = QuoteBranding.AST) -> str:
    """Адаптирует поставляемый HTML-шаблон к доступным полям и галерее."""
    source = (STANDARD / "templates" / "a4.html").read_text(encoding="utf-8")
    source = source.replace("<b>№ {{QUOTE_ID}} · {{DATE}}</b>", "<b>{{QUOTE_ID}} · {{DATE}}</b>")
    site = '<div class="site">avtonds<i>.</i>ru</div>'
    if branding == QuoteBranding.ANONYMOUS:
        source = source.replace("КП АСТ —", "Коммерческое предложение —")
        source = source.replace(
            '<div class="brand"><img class="logo" src="../assets/ast-logo.png" alt="АСТ"><div class="t"><b>АСТ</b><span>{{BRAND_SUBTITLE}}</span></div></div>',
            '<div class="brand"></div>',
        )
        source = source.replace(site, "")
    else:
        source = source.replace(
            site,
            '<div class="site">avtonds<i>.</i>ru'
            '<a class="site-email" href="mailto:zakaz@avtonds.ru">zakaz@avtonds.ru</a></div>',
        )
    for index in range(1, 6):
        key = f"PHOTO_{index}"
        tag = '<img src="{{' + key + '}}" alt="{{PHOTO_CAPTION}}">'
        source = source.replace(tag, "{% if " + key + " %}" + tag + "{% endif %}")
    source = source.replace(
        '<div class="gal">',
        '{% if PHOTO_1 or PHOTO_2 or PHOTO_3 or PHOTO_4 or PHOTO_5 %}<div class="gal">',
        1,
    )
    source = source.replace('</div><div class="cols">', '</div>{% endif %}<div class="cols">', 1)
    source = source.replace(
        " · {{COMPANY_DETAILS}}<br>{{CONTACT_LINE}}",
        "{% if contact_parts %}{% if COMPANY_NAME %} · Автомобили с НДС<br>{% endif %}"
        '<span class="offer-contact">{% for part in contact_parts %}'
        "{% if not loop.first %} · {% endif %}"
        '{% if part.href %}<a href="{{ part.href }}">{{ part.value }}</a>'
        "{% else %}{{ part.value }}{% endif %}{% endfor %}</span>{% endif %}",
    )
    source = source.replace(
        "{{MILEAGE}}<small>км</small>", "{{MILEAGE}}<small>{{MILEAGE_UNIT}}</small>"
    )
    source = source.replace(
        '<div class="k">{{MILEAGE}}', '<div class="k {{MILEAGE_STYLE}}">{{MILEAGE}}'
    )
    source = source.replace(
        '<div class="st"><div class="k">{{DELIVERY_SHORT}}'
        '<small>{{DELIVERY_UNIT}}</small></div>'
        '<div class="t">Срок поставки</div></div>',
        '<div class="st city-stat"><div class="k">{{DELIVERY_SHORT}}</div>'
        '<div class="t">{{DELIVERY_UNIT}}</div></div>',
    )
    source = source.replace(
        '<div class="trim">{{TRIM}}</div>',
        '{% if HERO_TRIM %}<div class="trim">{{HERO_TRIM}}</div>{% endif %}',
    )
    source = source.replace(
        "<dt>Комплектация</dt><dd>{{TRIM}}</dd>",
        "{% if TRIM %}<dt>Комплектация</dt><dd>{{TRIM}}</dd>{% endif %}",
    )
    source = source.replace(
        "<dt>Руль</dt><dd>{{STEERING}}</dd>", "<dt>Привод</dt><dd>{{DRIVE}}</dd>"
    )
    source = source.replace('<div class="tag">{{TAGLINE}}</div>', "")
    source = source.replace(
        "<span>{{COLOR}}</span>", "{% if COLOR %}<span>{{COLOR}}</span>{% endif %}"
    )
    source = source.replace(
        "<dt>Кузов / салон</dt><dd>{{BODY_INTERIOR}}</dd>",
        "{% if BODY_TYPE %}<dt>Кузов</dt><dd>{{BODY_TYPE}}</dd>{% endif %}"
        "{% if INTERIOR_COLOR %}<dt>Цвет салона</dt><dd>{{INTERIOR_COLOR}}</dd>{% endif %}",
    )
    layout = BeautifulSoup(source, "html.parser")
    for block in layout.select(".cols > .cond, .cols > .card:has(> ul), .why, .note"):
        block.decompose()
    cards = layout.select_one(".cols")
    assert cards is not None
    cards.append(
        BeautifulSoup(
            """
        <section class="card equipment">
            <h3>Оснащение</h3>
            {% if borrowed_equipment %}
            <p class="equipment-note">
                Оснащение аналогичной версии. Наличие опций у этого автомобиля требует
                подтверждения. <a href="{{ borrowed_equipment }}">Источник</a>
            </p>
            {% endif %}
            <div class="equipment-lists">
                {% for column in equipment_columns %}
                <ul>{% for feature in column %}<li>{{ feature.removesuffix(' (по каталогу)') }}</li>{% endfor %}</ul>
                {% endfor %}
            </div>
        </section>
    """,
            "html.parser",
        )
    )
    return str(layout)


def _cover_html(
    data: dict[str, object],
    images: list[bytes],
    features: list[str],
    fixed_price: bool,
    price: str,
    branding: QuoteBranding = QuoteBranding.AST,
    contacts: QuoteContacts | None = None,
) -> str:
    """Заполняет обложку и применяет печатную раскладку."""
    for index, key in enumerate(
        ("PHOTO_HERO", "PHOTO_1", "PHOTO_2", "PHOTO_3", "PHOTO_4", "PHOTO_5")
    ):
        data[key] = (
            f"https://proposal.invalid/photo-{index}.jpg"
            if index < len(images) and images[index] is not None
            else "../assets/photo-placeholder.svg"
            if index == 0
            else ""
        )
    template = Environment(autoescape=select_autoescape(default=True), undefined=StrictUndefined)
    split = (len(features) + 1) // 2
    equipment_columns = [
        [display_equipment_feature(feature) for feature in column]
        for column in (features[:split], features[split:])
        if column
    ]
    if not equipment_columns:
        equipment_columns = [["Оснащение требует уточнения"]]
    contact_parts = _contact_parts(contacts)
    html = template.from_string(_cover_template(branding)).render(
        **data,
        equipment_columns=equipment_columns,
        borrowed_equipment=data.get("BORROWED_EQUIPMENT_SOURCE"),
        contact_parts=contact_parts,
    )
    extended_equipment_styles = (
        ".hero,.hero img{height:98mm}"
        ".gal img{height:24mm}"
        ".equipment-lists{gap:3mm}"
        ".equipment-lists ul+ul{padding-left:3mm}"
        ".equipment-lists li{font-size:8pt;line-height:1.16;padding:.45mm 0 .45mm 3mm}"
        ".equipment-lists li::before{top:1.3mm;width:1.2mm;height:1.2mm}"
        if len(features) > 8
        else ""
    )
    long_equipment_styles = (
        ".gal img{height:20mm}"
        ".equipment{padding-top:3.3mm;padding-bottom:3.3mm}"
        ".equipment-lists li{font-size:7.6pt;line-height:1.12;padding-top:.3mm;padding-bottom:.3mm}"
        if sum(map(len, features)) > MAX_PRINTED_FEATURES * 65
        else ""
    )
    contact_styles = _contact_styles(contact_parts)
    model_length = len(str(data["MODEL_MAIN"]))
    # WeasyPrint handles the original flex layout differently from a browser.
    # Keep the text in the dark area and render the tags without overlapping.
    html = html.replace(
        "</style>",
        ".hx{width:48mm}.chips{display:block}"
        f".hx .model{{font-size:{45 if model_length <= 4 else 30 if model_length <= 9 else 23}pt}}"
        ".chips span{display:inline-block;margin:0 1mm 1mm 0}"
        ".st .k.mileage-new{font-size:13pt}"
        ".stats .st{min-width:0}"
        ".stats .st .k{height:8mm;line-height:8mm;white-space:nowrap}"
        ".stats .st .t{margin-top:0;line-height:3mm}"
        ".city-stat .t{font-size:5.7pt;letter-spacing:.08em;overflow-wrap:anywhere}"
        ".cols{grid-template-columns:62mm minmax(0,1fr)}"
        ".equipment-lists{display:flex;gap:4mm}"
        ".equipment-lists ul{flex:1;min-width:0;overflow-wrap:anywhere}"
        ".equipment-lists ul+ul{border-left:1px solid var(--line);padding-left:4mm}"
        "footer .site{text-align:right;line-height:1.15}"
        "footer .site-email{display:block;margin-top:1mm;color:#d5d9df;font-size:8pt;"
        "font-weight:400;letter-spacing:0;text-decoration:none}"
        + extended_equipment_styles
        + long_equipment_styles
        + contact_styles
        + (".price .v{font-size:19pt}" if fixed_price and len(price) > 12 else "")
        + "</style>",
        1,
    )
    return html


def _contact_styles(parts: list[ContactPart]) -> str:
    """Резервирует место внизу PDF с учётом длины адресов."""
    if not parts:
        return ""
    extra_lines = len(" · ".join(part.value for part in parts)) // 72
    footer_height = 17 + 3.8 * extra_lines
    hero_height = max(68, 94 - 3.8 * extra_lines)
    return (
        f".hero,.hero img{{height:{hero_height:g}mm}}.gal img{{height:20mm}}"
        f"footer{{height:{footer_height:g}mm;gap:4mm}}"
        "footer .c{min-width:0;flex:1;color:#d5d9df;font-size:8pt;overflow-wrap:anywhere}"
        "footer .site{flex:none}.offer-contact a{color:inherit;text-decoration:none}"
    )


def _asset_fetcher(images: list[bytes]) -> Callable[..., dict[str, object]]:
    """Ограничивает загрузку ресурсов вложенными фото и файлами стандарта."""
    root = STANDARD.resolve()

    def local_fetch(url: str, **kwargs: object) -> dict[str, object]:
        """Загружает один разрешённый ресурс для WeasyPrint."""
        if url.startswith("https://proposal.invalid/photo-") and url.endswith(".jpg"):
            number = url.removeprefix("https://proposal.invalid/photo-").removesuffix(".jpg")
            if number.isdigit() and int(number) < len(images) and images[int(number)] is not None:
                return {
                    "file_obj": io.BytesIO(images[int(number)] or b""),
                    "mime_type": "image/jpeg",
                }
        parsed = urlparse(url)
        path = Path(unquote(parsed.path)).resolve()
        if parsed.scheme != "file" or not path.is_relative_to(root):
            raise InvalidDocument("Only packaged standard assets are permitted")
        if path == root / "assets" / "photo-placeholder.svg":
            placeholder = (
                '<svg xmlns="http://www.w3.org/2000/svg" width="600" height="400">'
                '<rect width="600" height="400" fill="#d5d9df"/>'
                '<text x="300" y="205" text-anchor="middle" fill="#596273" '
                'font-family="sans-serif" font-size="25">Фото недоступно</text></svg>'
            ).encode()
            return {"file_obj": io.BytesIO(placeholder), "mime_type": "image/svg+xml"}
        return default_url_fetcher(url, **kwargs)

    return local_fetch


def render_offer(
    candidate: LeasingCandidate,
    total: Decimal,
    images: list[bytes | None] | None = None,
    *,
    fixed_price: bool = False,
    branding: QuoteBranding = QuoteBranding.AST,
    include_company_details: bool = False,
    contacts: QuoteContacts | None = None,
) -> bytes:
    """Формирует PDF и по запросу добавляет реквизиты только к фирменному КП."""
    listing = candidate.listing
    gallery = _gallery(proposal_photos(listing.photos) if images is None else images)
    price, price_note = _price_fields(total, fixed_price)
    fields = _cover_fields(candidate, images, price, price_note)
    fields["BORROWED_EQUIPMENT_SOURCE"] = listing.extra.get("borrowed_equipment_source")
    if branding == QuoteBranding.ANONYMOUS:
        fields["COMPANY_NAME"] = ""
    features = proposal_features(listing)
    html = _cover_html(fields, gallery, features, fixed_price, price, branding, contacts)
    content = HTML(
        string=html,
        base_url=str(STANDARD / "templates") + "/",
        url_fetcher=_asset_fetcher(gallery),
    ).write_pdf()
    if include_company_details and branding == QuoteBranding.AST:
        return append_company_details(content)
    return content
