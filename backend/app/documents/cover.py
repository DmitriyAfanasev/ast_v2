"""Поля, шаблон и стили обложки КП."""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

from bs4 import BeautifulSoup
from jinja2 import Environment, StrictUndefined, select_autoescape
from pydantic import JsonValue

from app.domain.quote_contacts import QuoteContacts
from app.offers.models import OfferCandidate
from app.offers.vehicle import (
    MAX_PRINTED_FEATURES,
    display_color,
    display_equipment_feature,
    display_trim,
    display_vehicle,
    hero_trim,
)
from app.quotes.models import QuoteBranding
from app.services.photo_review import ReviewedPhotos

STANDARD = Path(__file__).resolve().parents[3] / "vendor" / "ast-kp-standard"


def price_fields(total: Decimal, fixed_price: bool) -> tuple[str, str]:
    """Форматирует цену и подписи о НДС для выбранного способа расчёта.

    :param total: Итоговая стоимость в рублях.
    :param fixed_price: Задана ли цена вручную.
    :returns: Поля цены для отображения.
    """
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


def cover_fields(
    candidate: OfferCandidate,
    images: list[bytes | None] | None,
    price: str,
    price_note: str,
) -> dict[str, JsonValue]:
    """Готовит поля автомобиля и условий предложения для шаблона обложки.

    :param candidate: Кандидат для подготовки КП.
    :param images: Снимки в порядке обработки.
    :param price: Цена автомобиля.
    :param price_note: Пояснение к цене.
    :returns: Поля записи в формате JSON.
    """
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
            "COUNTRY": "Россия" if listing.country == "RU" else listing.country,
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
    """Хранит видимый текст и необязательную ссылку для подписи КП.

    :ivar value: Исходное значение для проверки.
    :ivar href: Адрес ссылки.
    """

    value: str
    href: str | None = None


def _contact_parts(contacts: QuoteContacts | None) -> list[ContactPart]:
    """Собирает имя, номер для звонка и адрес для письма в порядке печати.

    :param contacts: Контакты менеджера или None без персональных данных.
    :returns: Части контактного блока.
    """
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
    """Адаптирует поставляемый HTML-шаблон к доступным полям и галерее.

    :param branding: Вариант оформления КП.
    :returns: Шаблон обложки.
    """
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
        "<small>{{DELIVERY_UNIT}}</small></div>"
        '<div class="t">Срок поставки</div></div>',
        '<div class="st location-stat"><div class="k">{{COUNTRY}}</div>'
        '<div class="t">Местоположение</div></div>',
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
    source = source.replace("<span>{{AVAILABILITY}}</span>", "")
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
            <h3>{{ section_title }}</h3>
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


def _specifications(data: dict[str, JsonValue]) -> list[str]:
    """Собирает только известные параметры автомобиля без заглушек шаблона.

    :param data: Входные данные операции.
    :returns: Строки характеристик.
    """
    fields = (
        ("ENGINE_DESCRIPTION", "Двигатель"),
        ("TRANSMISSION", "Коробка передач"),
        ("DRIVE", "Привод"),
        ("BODY_TYPE", "Кузов"),
        ("YEAR", "Год выпуска"),
        ("COLOR", "Цвет кузова"),
    )
    return [
        f"{label}: {data[key]}"
        for key, label in fields
        if data.get(key) and data[key] not in ("—", "Не указан", "Не указана", "Не указано")
    ]


def cover_html(
    data: dict[str, JsonValue],
    images: list[bytes],
    features: list[str],
    fixed_price: bool,
    price: str,
    branding: QuoteBranding = QuoteBranding.AST,
    contacts: QuoteContacts | None = None,
) -> str:
    """Заполняет обложку и применяет печатную раскладку.

    :param data: Входные данные операции.
    :param images: Снимки в порядке обработки.
    :param features: Опции для печати в КП.
    :param fixed_price: Задана ли цена вручную.
    :param price: Цена автомобиля.
    :param branding: Вариант оформления КП.
    :param contacts: Контакты менеджера или None без персональных данных.
    :returns: Разметка обложки КП.
    """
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
    section_title = "Оснащение"
    if not features:
        features = _specifications(data)
        if features:
            section_title = "Технические характеристики"
    elif data.get("BASE_EQUIPMENT"):
        section_title = "Базовое оснащение модели"
    elif any(item.endswith(" (по каталогу)") for item in features):
        section_title = "Оснащение по каталогу"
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
        section_title=section_title,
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
    return html.replace(
        "</style>",
        ".hx{width:48mm}.chips{display:block}"
        f".hx .model{{font-size:{45 if model_length <= 4 else 30 if model_length <= 9 else 23}pt}}"
        ".chips span{display:inline-block;margin:0 1mm 1mm 0}"
        ".st .k.mileage-new{font-size:13pt}"
        ".stats .st{min-width:0}"
        ".stats .st .k{height:8mm;line-height:8mm;white-space:nowrap}"
        ".stats .st .t{margin-top:0;line-height:3mm}"
        ".location-stat{padding-left:2mm}"
        ".location-stat .t{font-size:5.7pt;letter-spacing:.02em}"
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


def _contact_styles(parts: list[ContactPart]) -> str:
    """Резервирует место внизу PDF с учётом длины адресов.

    :param parts: Части сообщения.
    :returns: Стили контактного блока.
    """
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
