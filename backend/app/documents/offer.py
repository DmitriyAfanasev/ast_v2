"""Подготовка страниц коммерческого предложения и рендеринг PDF по стандарту АСТ."""

import io
import json
import re
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote, urlparse

from bs4 import BeautifulSoup
from jinja2 import Environment, StrictUndefined, select_autoescape
from weasyprint import HTML, default_url_fetcher
from weasyprint.document import Document

from app.documents.photos import proposal_photo
from app.domain.errors import InvalidDocument
from app.domain.schemas import CarListing
from app.domain.taxonomy import normalize_taxonomy
from app.services.leasing_selection import LeasingCandidate, VatStatus
from app.services.photo_review import ReviewedPhotos

STANDARD = Path(__file__).resolve().parents[3] / "vendor" / "ast-kp-standard"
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


def proposal_photos(
    urls: list[str],
) -> list[bytes | None]:
    """Загружает до шести разных фотографий из объявления."""
    images: list[bytes | None] = []
    for url in urls[:16]:
        if (image := proposal_photo([url])) is not None and image not in images:
            images.append(image)
        if len(images) == 6:
            break
    return images


def _is_drive_type(
    item: str,
) -> bool:
    """Определяет отдельное указание типа привода, не затрагивая другие опции."""
    return bool(re.fullmatch(
        r"\s*(?:(?:полный|передний|задний)\s+привод|привод\s*[:—-]?\s*(?:полный|передний|задний|4wd|awd|fwd|rwd)|4wd|awd|fwd|rwd)\s*",
        item,
        re.IGNORECASE,
    ))


def proposal_features(
    listing: CarListing,
) -> list[str]:
    """Выбирает подтверждённое оснащение для первой страницы КП."""
    result: list[str] = []
    technical = re.compile(
        r"подвеск|кол[её]сн\w*\s+баз|топливн\w*\s+бак|"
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
        r"подвеск\w*.*(?:пневмо|адаптив|активн|регулируем)|(?:пневмо|адаптив|активн)\w*\s+подвеск",
        r"камер\w*.*(?:360|кругов)|кругов\w*\s+обзор",
        r"массаж.*сиден|сиден\w*.*массаж",
        r"вентиляц\w*.*сиден|сиден\w*.*вентиляц",
        r"подогрев.*сиден|обогрев.*сиден|сиден\w*.*подогрев",
        r"автодоводчик|доводчик",
        r"адаптивн.*круиз",
        r"слеп\w*\s+зон|blind\s*spot|смен\w*\s+полос|удержани\w*\s+полос|помощ\w*.*полос",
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
    return result[:12]


def display_trim(
    value: object,
) -> str:
    """Возвращает название комплектации, исключая счётчик опций."""
    text = " ".join(str(value or "").split())
    if re.fullmatch(r"\d+\s+опци(?:я|и|й)", text, re.IGNORECASE):
        return ""
    return text


def display_model(
    value: str,
) -> str:
    """Преобразует код модели площадки в название для печати."""
    value = value.strip().replace("_", "-")
    if value.islower() and (re.fullmatch(r"[a-z]+-?\d+[a-z0-9-]*", value) or re.fullmatch(r"[a-z]{2}", value)):
        return value.upper()
    return value


def hero_trim(
    model: str,
    trim: str,
) -> str:
    """Убирает из строки комплектации повтор названия модели на обложке."""
    return re.sub(r"^" + re.escape(model) + r"(?=$|[\s,])\s*", "", trim, count=1, flags=re.IGNORECASE).strip(" ,")


def display_color(
    value: object,
    photo_color: str | None = None,
) -> str:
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


def _gallery(
    images: list[bytes | None],
) -> list[bytes]:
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


def _price_fields(
    candidate: LeasingCandidate,
    total: Decimal,
    fixed_price: bool,
) -> tuple[str, str, str]:
    """Форматирует цену и подписи о НДС для выбранного способа расчёта."""
    if fixed_price:
        rubles, kopecks = f"{total:,.2f}".split(".")
        price = rubles.replace(",", " ")
        if kopecks != "00":
            price += f",{kopecks}"
        price_note = ""
        brand_subtitle = ""
    else:
        price = f"{total:,.0f}".replace(",", " ")
        vat_known = candidate.vat != VatStatus.UNKNOWN
        price_note = "Расчётная цена с НДС" if vat_known else "НДС в объявлении не подтверждён"
        brand_subtitle = "Авто с НДС" if vat_known else "НДС требует подтверждения"
    return price, price_note, brand_subtitle


def _cover_fields(
    candidate: LeasingCandidate,
    images: list[bytes | None] | None,
    price: str,
    price_note: str,
    brand_subtitle: str,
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
        body_color = display_color(listing.color, images.body_color)
        interior_color = display_color(interior_color, images.interior_color)
    drive = str(attributes.get("Привод") or "").strip()
    drive = drive[:1].upper() + drive[1:]
    model = display_model(listing.model)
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
            "MAKE": (listing.brand.upper() if len(listing.brand) <= 3 else listing.brand.title())
            if listing.brand.islower()
            else listing.brand,
            "MODEL_MAIN": model,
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
            "PRICE_LABEL": "Предварительная цена",
            "PRICE_INCLUDES": price_note,
            "TRIM": trim,
            "HERO_TRIM": hero_trim(model, trim),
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
            "BRAND_SUBTITLE": brand_subtitle,
            "QUOTE_ID": "Предварительное",
            "DATE": datetime.now().strftime("%d.%m.%Y"),
            "COMPANY_NAME": "АСТ",
            "PHOTO_CAPTION": "Фото из объявления, принадлежность автомобилю не подтверждена",
            "COMPANY_DETAILS": "",
            "CONTACT_LINE": "",
            "WHY_1_TITLE": "Наличие",
            "WHY_1_TEXT": listing.city or "Не подтверждено",
            "WHY_2_TITLE": "НДС",
            "WHY_2_TEXT": (
                "Включён в цену"
                if candidate.vat == VatStatus.INCLUDED
                else "Требует подтверждения"
                if candidate.vat == VatStatus.UNKNOWN
                else "Без НДС в объявлении"
            ),
            "WHY_3_TITLE": "Состояние",
            "WHY_3_TEXT": (
                "Новый"
                if listing.extra.get("vehicle_condition") == "new"
                else str(attributes.get("Состояние") or "Не указано")
            ),
            "WHY_4_TITLE": "Условия",
            "WHY_4_TEXT": "По согласованию",
        }
    )
    return data


def _cover_template() -> str:
    """Адаптирует поставляемый HTML-шаблон к доступным полям и галерее."""
    source = (STANDARD / "templates" / "a4.html").read_text(encoding="utf-8")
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
        " · {{COMPANY_DETAILS}}", "{% if COMPANY_DETAILS %} · {{COMPANY_DETAILS}}{% endif %}"
    )
    source = source.replace(
        "{{MILEAGE}}<small>км</small>", "{{MILEAGE}}<small>{{MILEAGE_UNIT}}</small>"
    )
    source = source.replace(
        '<div class="k">{{MILEAGE}}', '<div class="k {{MILEAGE_STYLE}}">{{MILEAGE}}'
    )
    source = source.replace('<div class="t">Срок поставки</div>', "")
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
    source = source.replace(
        '<div class="st"><div class="k">{{DELIVERY_SHORT}}',
        '<div class="st city-stat"><div class="k">{{DELIVERY_SHORT}}',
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
    listing: CarListing,
    data: dict[str, object],
    images: list[bytes],
    features: list[str],
    fixed_price: bool,
    price: str,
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
    equipment_columns = [column for column in (features[:split], features[split:]) if column]
    if not equipment_columns:
        equipment_columns = [["Оснащение требует уточнения"]]
    html = template.from_string(_cover_template()).render(
        **data, equipment_columns=equipment_columns
    )
    # WeasyPrint handles the original flex layout differently from a browser.
    # Keep the text in the dark area and render the tags without overlapping.
    html = html.replace(
        "</style>",
        ".hx{width:48mm}.chips{display:block}"
        f".hx .model{{font-size:{45 if len(listing.model) <= 4 else 30 if len(listing.model) <= 9 else 23}pt}}"
        ".chips span{display:inline-block;margin:0 1mm 1mm 0}"
        ".st .k.mileage-new{font-size:13pt}"
        ".city-stat .k{line-height:1.2;overflow-wrap:anywhere}"
        ".city-stat .k small{display:block;margin:1mm 0 0;font-size:7pt;line-height:1.15;"
        "overflow-wrap:anywhere}"
        ".cols{grid-template-columns:62mm minmax(0,1fr)}"
        ".equipment-lists{display:flex;gap:4mm}"
        ".equipment-lists ul{flex:1;min-width:0;overflow-wrap:anywhere}"
        ".equipment-lists ul+ul{border-left:1px solid var(--line);padding-left:4mm}"
        + (".price .v{font-size:19pt}" if fixed_price and len(price) > 12 else "")
        + "</style>",
        1,
    )
    return html


def _asset_fetcher(
    images: list[bytes],
) -> Callable[..., dict[str, object]]:
    """Ограничивает загрузку ресурсов вложенными фото и файлами стандарта."""
    root = STANDARD.resolve()

    def local_fetch(
        url: str,
        **kwargs: object,
    ) -> dict[str, object]:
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


def _append_specs(
    document: Document,
    listing: CarListing,
) -> Document:
    """Добавляет характеристики модификации на отдельных страницах."""
    specs = listing.extra.get("catalog_specs")
    if isinstance(specs, dict) and specs:
        # A separate document avoids the fixed A4 cover's overflow clipping the appendix.
        rows = [
            (str(k)[:150], str(v)[:500])
            for k, v in specs.items()
            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
        ][:100]
        if rows:
            appendix_template = Environment(autoescape=True).from_string("""<!doctype html>
                <html lang="ru"><head><meta charset="utf-8"><style>
                @page { size: A4; margin: 15mm; }
                body { font-family: sans-serif; font-size: 9pt; color: #111318; }
                h1 { font-size: 17pt; margin: 0 0 4mm; }
                p { color: #5b626b; margin: 0 0 6mm; }
                table { width: 100%; border-collapse: collapse; table-layout: fixed; }
                tr { break-inside: avoid; } td { border-bottom: 1px solid #dadde2;
                padding: 2mm; vertical-align: top; overflow-wrap: anywhere; }
                .name { color: #5b626b; width: 27%; } .value { width: 23%; }
                </style></head><body><h1>Характеристики модификации</h1>
                <p>Данные каталога площадки; характеристики конкретного автомобиля
                требуют подтверждения.</p><table>
                {% for left, right in pairs %}<tr><td class="name">{{ left[0] }}</td>
                <td class="value">{{ left[1] }}</td>{% if right %}
                <td class="name">{{ right[0] }}</td><td class="value">{{ right[1] }}</td>
                {% else %}<td></td><td></td>{% endif %}</tr>{% endfor %}</table></body></html>""")
            split = (len(rows) + 1) // 2
            pairs = [
                (row, rows[i + split] if i + split < len(rows) else None)
                for i, row in enumerate(rows[:split])
            ]
            appendix = HTML(string=appendix_template.render(pairs=pairs)).render()
            document = document.copy(document.pages + appendix.pages)
    return document


def _append_equipment(
    document: Document,
    listing: CarListing,
    features: list[str],
) -> Document:
    """Добавляет оставшееся оснащение с указанием происхождения данных."""
    catalog_equipment = listing.extra.get("catalog_equipment")
    catalog_items = (
        [item for item in catalog_equipment if isinstance(item, str) and item.strip()]
        if isinstance(catalog_equipment, list)
        else []
    )
    # Show each option only once, keeping catalogue provenance for the remainder.
    shown = {" ".join(item.removesuffix(" (по каталогу)").split()).casefold() for item in features}

    def remaining(
        items: list[str],
    ) -> list[str]:
        """Выбирает ещё не показанные позиции в исходном порядке."""
        result = []
        for item in items:
            value = " ".join(item.split())
            key = value.casefold()
            if value and not _is_drive_type(value) and key not in shown:
                shown.add(key)
                result.append(value)
        return result

    remaining_equipment = remaining(listing.equipment)
    remaining_catalog = remaining(catalog_items)
    if remaining_equipment or remaining_catalog:
        equipment_template = Environment(
            autoescape=True
        ).from_string("""<!doctype html>
            <html lang="ru"><head><meta charset="utf-8"><style>
            @page { size: A4; margin: 15mm; }
            body { font-family: sans-serif; font-size: 9pt; color: #111318; }
            h1 { font-size: 17pt; margin: 0 0 4mm; }
            li { padding: 1.4mm 0; break-inside: avoid; }
            </style></head><body><h1>Дополнительное оснащение</h1>
            {% if equipment %}<ul>{% for item in equipment %}<li>{{ item }}</li>{% endfor %}</ul>{% endif %}
            {% if catalog %}<h2>Оснащение по каталогу комплектации</h2>
            <p>Оснащение конкретного автомобиля требует подтверждения.</p>
            <ul>{% for item in catalog %}<li>{{ item }}</li>{% endfor %}</ul>{% endif %}</body></html>""")
        appendix = HTML(
            string=equipment_template.render(
                equipment=remaining_equipment, catalog=remaining_catalog
            )
        ).render()
        document = document.copy(document.pages + appendix.pages)
    return document


def render_offer(
    candidate: LeasingCandidate,
    total: Decimal,
    images: list[bytes | None] | None = None,
    *,
    fixed_price: bool = False,
) -> bytes:
    """Формирует PDF из проверенных фото, карточки автомобиля и локального стандарта."""
    listing = candidate.listing
    gallery = _gallery(proposal_photos(listing.photos) if images is None else images)
    price, price_note, subtitle = _price_fields(candidate, total, fixed_price)
    fields = _cover_fields(candidate, images, price, price_note, subtitle)
    features = proposal_features(listing)
    html = _cover_html(listing, fields, gallery, features, fixed_price, price)
    document = HTML(
        string=html,
        base_url=str(STANDARD / "templates") + "/",
        url_fetcher=_asset_fetcher(gallery),
    ).render()
    document = _append_specs(document, listing)
    return _append_equipment(document, listing, features).write_pdf()
