"""Search and prepare one leasing offer for an incoming email."""

import asyncio
import io
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import httpx
from bs4 import BeautifulSoup
from jinja2 import Environment, StrictUndefined, select_autoescape
from weasyprint import HTML, default_url_fetcher

from app.core.config import Settings
from app.documents.photos import proposal_photo
from app.domain.listing_data import merge_listing_data
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import color_alternatives, normalize_taxonomy
from app.llm.leasing import extract_request, leasing_client, photo_client
from app.llm.listing_analysis import analyze_listing
from app.providers.base import (
    Provider,
    ProviderAccessRestricted,
    ProviderRequestRejected,
    ProviderUnavailable,
)
from app.providers.registry import get_provider
from app.services.leasing_selection import (
    POPULAR_COLOR_PREMIUM_RUB,
    LeasingCandidate,
    VatStatus,
    color_priority,
    final_price,
    listing_vat,
    score_listing,
    select_candidate,
    use_default_color_priority,
)
from app.services.offer_progress import OfferStage, ProviderSearchStatus, ReportProgress
from app.services.photo_review import ReviewedPhotos, prepare_reviewed_photos

log = logging.getLogger(__name__)
STANDARD = Path(__file__).resolve().parents[3] / "vendor" / "ast-kp-standard"
RUSSIAN_PROVIDERS = frozenset({"auto_ru", "drom"})
PROVIDER_ALIASES = {"auto.ru": "auto_ru", "autoru": "auto_ru"}
COLOR_LABELS = {
    "black": "Чёрный", "white": "Белый", "grey": "Серый", "silver": "Серебристый",
    "blue": "Синий", "red": "Красный", "green": "Зелёный", "brown": "Коричневый",
    "beige": "Бежевый", "yellow": "Жёлтый", "orange": "Оранжевый",
}


@dataclass(frozen=True)
class PreparedOffer:
    pdf: bytes
    listing_url: str | None


class OfferPreparationError(RuntimeError):
    """A preparation failure with a reason safe to show in mail history."""


def proposal_photos(urls: list[str]) -> list[bytes | None]:
    """Fill photo slots with distinct available images from the listing."""
    images: list[bytes | None] = []
    for url in urls[:16]:
        if (image := proposal_photo([url])) is not None and image not in images:
            images.append(image)
        if len(images) == 6:
            break
    return images


def proposal_features(listing: CarListing) -> list[str]:
    """Select a short, sourced summary for the first page."""
    attrs = listing.extra.get("attributes")
    drive = str(attrs.get("Привод", "")) if isinstance(attrs, dict) else ""
    result = ["Полный привод"] if drive.casefold().strip() in {"полный", "4wd", "awd"} else []
    technical = re.compile(r"подвеск|кол[её]сн\w*\s+баз|топливн\w*\s+бак|"
                           r"\b\d+\s+мест(?:а)?\b|\bмест\s*:\s*\d+", re.IGNORECASE)
    catalog = listing.extra.get("catalog_equipment")
    catalog_items = [item.strip() for item in catalog if isinstance(item, str) and item.strip()] if isinstance(catalog, list) else []
    items = list(dict.fromkeys(item.strip() for item in listing.equipment
                               if item.strip() and not technical.search(item)
                               and not re.fullmatch(r"\d+\s+опци(?:я|и|й)", item.strip(), re.IGNORECASE)))
    items.extend(f"{item} (по каталогу)" for item in catalog_items
                 if not technical.search(item) and item.casefold() not in {value.casefold() for value in items})
    preferences = (
        r"цифров\w*\s+(?:панел\w*|прибор\w*)|виртуальн\w*\s+(?:панел\w*|прибор\w*|cockpit)|virtual\s+cockpit",
        r"мультимеди\w*.*(?:экран|диспле|систем)|(?:экран|диспле\w*).*(?:мультимеди|сенсор)|сенсорн\w*\s+(?:экран|диспле)",
        r"многофункциональн\w*\s+рул|мультирул",
        r"панорам|sky\s*lounge",
        r"подвеск\w*.*(?:пневмо|адаптив|активн|регулируем)|(?:пневмо|адаптив|активн)\w*\s+подвеск",
        r"камер\w*.*(?:360|кругов)|кругов\w*\s+обзор",
        r"массаж.*сиден|сиден\w*.*массаж", r"вентиляц\w*.*сиден|сиден\w*.*вентиляц",
        r"подогрев.*сиден|обогрев.*сиден|сиден\w*.*подогрев", r"автодоводчик|доводчик",
        r"адаптивн.*круиз",
        r"слеп\w*\s+зон|blind\s*spot|смен\w*\s+полос|удержани\w*\s+полос|помощ\w*.*полос",
        r"памят\w*.*(?:сиден|сидень|настроек)|(?:сиден\w*|сидень\w*).*памят",
        r"бесключев\w*|комфортн\w*\s+доступ|ключ\w*.*(?:доступ|запуск)",
        r"проекцион.*дисплей|проекц\w*\s+на\s+лобов",
        r"аудиосистем|harman|bang\s*\&\s*olufsen|bose|bowers",
        r"адаптивн.*фар|матричн\w*\s+фар|светодиодн.*фар", r"климат", r"carplay|android\s+auto",
        r"легкосплавн\w*\s+диск|лит\w*\s+диск", r"(?:кожан\w*|кож\w*|ч[её]рн\w*).*(?:обивк|сиден|салон)",
        r"камер\w*.*задн|парков|круиз|курсовой устойчивости|m\s*sport",
    )
    for pattern in preferences:
        for item in items:
            if len(item) <= 100 and item not in result and re.search(pattern, item, re.IGNORECASE):
                result.append(item)
                break
    result.extend(item for item in items if len(item) <= 100 and item not in result)
    return result[:12]


def display_trim(value: object) -> str:
    """An option count from a marketplace is not a trim name."""
    text = " ".join(str(value or "").split())
    if re.fullmatch(r"\d+\s+опци(?:я|и|й)", text, re.IGNORECASE):
        return ""
    return text


def display_model(value: str) -> str:
    """Turn marketplace slugs into readable model names without changing mixed-case names."""
    value = value.strip().replace("_", "-")
    if value.islower() and re.fullmatch(r"[a-z]+-?\d+[a-z0-9-]*", value):
        return value.upper()
    return value


def display_color(value: object, photo_color: str | None = None) -> str:
    if isinstance(value, str):
        canonical = normalize_taxonomy("color", value)
        if canonical and canonical not in {
            "-", "—", "не указан", "не указана", "не указано", "нет данных",
            "неизвестно", "unknown", "none", "null", "n/a",
        }:
            return COLOR_LABELS.get(canonical, value.strip())
    inferred = COLOR_LABELS.get(photo_color or "")
    return inferred or ""


def prioritize_search_results(
    listings: list[CarListing], filters: CarSearchFilters,
) -> list[CarListing]:
    """Check complete matches first; keep incomplete summaries eligible for detail lookup."""
    modification = CarSearchFilters(modification=filters.modification) if filters.modification else None
    use_color = use_default_color_priority(filters)
    def group(listing: CarListing) -> tuple[bool, bool]:
        return (score_listing(listing, filters) is None,
                modification is not None and score_listing(listing, modification) is None)
    minima: dict[tuple[bool, bool], Decimal] = {}
    for listing in listings:
        if listing.price > 0:
            key = group(listing)
            minima[key] = min(minima.get(key, listing.price), listing.price)
    def rank(listing: CarListing) -> tuple:
        key = group(listing)
        price = listing.price if listing.price > 0 else Decimal("Infinity")
        within = use_color and price <= minima.get(key, Decimal(0)) + POPULAR_COLOR_PREMIUM_RUB
        return (*key, not within if use_color else False,
                color_priority(listing, within), price)
    return sorted(listings, key=rank)


def render_offer(
    candidate: LeasingCandidate, total: Decimal, images: list[bytes | None] | None = None,
    *, fixed_price: bool = False,
) -> bytes:
    """Render a preliminary A4 PDF, using only packaged local resources."""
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
    if images is None:
        raw = proposal_photos(listing.photos)
        images = [photo for photo in raw if photo is not None][:6]
    if not images or not images[0]:
        raise ValueError("Невозможно создать КП без основного фото автомобиля")
    cover = images[0] if images else None
    unique_images: list[bytes | None] = [cover]
    for photo in images[1:]:
        if photo is not None and photo not in unique_images:
            unique_images.append(photo)
        if len(unique_images) == 6:
            break
    images = unique_images
    raw_attributes = listing.extra.get("attributes")
    attributes = raw_attributes if isinstance(raw_attributes, dict) else {}
    drive = attributes.get("Привод")
    is_new_without_mileage = listing.mileage_km in (None, 0) and listing.extra.get("vehicle_condition") == "new"
    fuel = {
        "petrol": "Бензин", "diesel": "Дизель", "hybrid": "Гибрид", "electric": "Электро",
    }.get(listing.fuel_type or "", listing.fuel_type or "Не указано")
    if fixed_price:
        rubles, kopecks = f"{total:,.2f}".split(".")
        price = rubles.replace(",", " ")
        if kopecks != "00":
            price += f",{kopecks}"
        price_label = "Предварительная цена"
        price_note = ""
        brand_subtitle = ""
    else:
        price = f"{total:,.0f}".replace(",", " ")
        price_label = "Предварительная цена"
        vat_known = candidate.vat != VatStatus.UNKNOWN
        price_note = "Расчётная цена с НДС" if vat_known else "НДС в объявлении не подтверждён"
        brand_subtitle = "Авто с НДС" if vat_known else "НДС требует подтверждения"
    data = json.loads((STANDARD / "data" / "quote.example.json").read_text(encoding="utf-8"))
    data.update({key: "—" for key in data})
    data.update(
        {
            "MAKE": (listing.brand.upper() if len(listing.brand) <= 3 else listing.brand.title())
            if listing.brand.islower() else listing.brand,
            "MODEL_MAIN": display_model(listing.model),
            "MODEL_SUFFIX": "",
            "YEAR": str(listing.year or "—"),
            "MILEAGE": ("Новый" if is_new_without_mileage else
                        f"{listing.mileage_km:,}".replace(",", " ")
                        if listing.mileage_km is not None else "—"),
            "MILEAGE_UNIT": "км" if listing.mileage_km is not None and not is_new_without_mileage else "",
            "MILEAGE_STYLE": "mileage-new" if is_new_without_mileage else "",
            "DELIVERY_SHORT": "РФ" if listing.country == "RU" else listing.country,
            "DELIVERY_UNIT": listing.city or "",
            "CLIENT_PRICE": price + " ₽",
            "PRICE_LABEL": price_label,
            "PRICE_INCLUDES": price_note,
            "TRIM": display_trim(listing.extra.get("equipment_display")),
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
            "TRANSMISSION": {"automatic": "Автомат", "manual": "Механика",
                             "robot": "Роботизированная", "cvt": "Вариатор"}.get(
                listing.transmission or "", listing.transmission or "Не указана"
            ),
            "ENGINE_DESCRIPTION": " · ".join(str(value) for value in (
                (f"{listing.engine_volume_cm3 / 1000:g} л" if listing.engine_volume_cm3
                 else listing.extra.get("engine_volume_display")),
                fuel if listing.fuel_type else None,
                f"{listing.power_hp} л.с." if listing.power_hp else None,
            ) if value) or "Не указан",
            "BRAND_SUBTITLE": brand_subtitle,
            "QUOTE_ID": "Предварительное",
            "DATE": datetime.now().strftime("%d.%m.%Y"),
            "COMPANY_NAME": "АСТ",
            "PHOTO_CAPTION": "Фото из объявления, принадлежность автомобилю не подтверждена"
            if any(images)
            else "Фото не предоставлено",
            "COMPANY_DETAILS": "",
            "CONTACT_LINE": "",
            "WHY_1_TITLE": "Наличие",
            "WHY_1_TEXT": listing.city or "Не подтверждено",
            "WHY_2_TITLE": "НДС",
            "WHY_2_TEXT": ("Включён в цену" if candidate.vat == VatStatus.INCLUDED
                           else "Требует подтверждения" if candidate.vat == VatStatus.UNKNOWN
                           else "Без НДС в объявлении"),
            "WHY_3_TITLE": "Состояние",
            "WHY_3_TEXT": ("Новый" if listing.extra.get("vehicle_condition") == "new"
                           else str(attributes.get("Состояние") or "Не указано")),
            "WHY_4_TITLE": "Условия",
            "WHY_4_TEXT": "По согласованию",
        }
    )
    for index, key in enumerate(
        ("PHOTO_HERO", "PHOTO_1", "PHOTO_2", "PHOTO_3", "PHOTO_4", "PHOTO_5")
    ):
        data[key] = (
            f"https://proposal.invalid/photo-{index}.jpg"
            if index < len(images) and images[index] is not None
            else "../assets/photo-placeholder.svg" if index == 0 else ""
        )
    template = Environment(autoescape=select_autoescape(default=True), undefined=StrictUndefined)
    source = (STANDARD / "templates" / "a4.html").read_text(encoding="utf-8")
    for index in range(1, 6):
        key = f"PHOTO_{index}"
        tag = '<img src="{{' + key + '}}" alt="{{PHOTO_CAPTION}}">'
        source = source.replace(tag, '{% if ' + key + ' %}' + tag + '{% endif %}')
    source = source.replace('<div class="gal">',
                            '{% if PHOTO_1 or PHOTO_2 or PHOTO_3 or PHOTO_4 or PHOTO_5 %}'
                            '<div class="gal">', 1)
    source = source.replace('</div><div class="cols">',
                            '</div>{% endif %}<div class="cols">', 1)
    source = source.replace(" · {{COMPANY_DETAILS}}", "{% if COMPANY_DETAILS %} · {{COMPANY_DETAILS}}{% endif %}")
    source = source.replace('{{MILEAGE}}<small>км</small>',
                            '{{MILEAGE}}<small>{{MILEAGE_UNIT}}</small>')
    source = source.replace('<div class="k">{{MILEAGE}}',
                            '<div class="k {{MILEAGE_STYLE}}">{{MILEAGE}}')
    source = source.replace('<div class="t">Срок поставки</div>', '')
    source = source.replace('<div class="trim">{{TRIM}}</div>',
                            '{% if TRIM %}<div class="trim">{{TRIM}}</div>{% endif %}')
    source = source.replace('<dt>Комплектация</dt><dd>{{TRIM}}</dd>',
                            '{% if TRIM %}<dt>Комплектация</dt><dd>{{TRIM}}</dd>{% endif %}')
    source = source.replace('<dt>Руль</dt><dd>{{STEERING}}</dd>',
                            '<dt>Привод</dt><dd>{{DRIVE}}</dd>')
    source = source.replace('<div class="tag">{{TAGLINE}}</div>', '')
    source = source.replace('<span>{{COLOR}}</span>',
                            '{% if COLOR %}<span>{{COLOR}}</span>{% endif %}')
    source = source.replace(
        '<dt>Кузов / салон</dt><dd>{{BODY_INTERIOR}}</dd>',
        '{% if BODY_TYPE %}<dt>Кузов</dt><dd>{{BODY_TYPE}}</dd>{% endif %}'
        '{% if INTERIOR_COLOR %}<dt>Цвет салона</dt><dd>{{INTERIOR_COLOR}}</dd>{% endif %}',
    )
    source = source.replace(
        '<div class="st"><div class="k">{{DELIVERY_SHORT}}',
        '<div class="st city-stat"><div class="k">{{DELIVERY_SHORT}}',
    )
    layout = BeautifulSoup(source, "html.parser")
    for block in layout.select(".cols > .cond, .cols > .card:has(> ul), .why, .note"):
        block.decompose()
    features = proposal_features(listing)
    split = (len(features) + 1) // 2
    equipment_columns = [column for column in (features[:split], features[split:]) if column]
    if not equipment_columns:
        equipment_columns = [["Оснащение требует уточнения"]]
    if equipment_columns:
        cards = layout.select_one(".cols")
        assert cards is not None
        cards.append(BeautifulSoup("""
            <section class="card equipment">
                <h3>Оснащение</h3>
                <div class="equipment-lists">
                    {% for column in equipment_columns %}
                    <ul>{% for feature in column %}<li>{{ feature }}</li>{% endfor %}</ul>
                    {% endfor %}
                </div>
            </section>
        """, "html.parser"))
    html = template.from_string(str(layout)).render(**data, equipment_columns=equipment_columns)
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
    root = STANDARD.resolve()

    def local_fetch(url: str, **kwargs: object) -> dict:
        from urllib.parse import unquote, urlparse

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
            raise ValueError("Only packaged standard assets are permitted")
        if path == root / "assets" / "photo-placeholder.svg":
            placeholder = (
                '<svg xmlns="http://www.w3.org/2000/svg" width="600" height="400">'
                '<rect width="600" height="400" fill="#d5d9df"/>'
                '<text x="300" y="205" text-anchor="middle" fill="#596273" '
                'font-family="sans-serif" font-size="25">Фото недоступно</text></svg>'
            ).encode()
            return {"file_obj": io.BytesIO(placeholder), "mime_type": "image/svg+xml"}
        return default_url_fetcher(url, **kwargs)

    document = HTML(
        string=html, base_url=str(STANDARD / "templates") + "/", url_fetcher=local_fetch
    ).render()
    specs = listing.extra.get("catalog_specs")
    if isinstance(specs, dict) and specs:
        # A separate document avoids the fixed A4 cover's overflow clipping the appendix.
        rows = [(str(k)[:150], str(v)[:500]) for k, v in specs.items()
                if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()][:100]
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
            pairs = [(row, rows[i + split] if i + split < len(rows) else None)
                     for i, row in enumerate(rows[:split])]
            appendix = HTML(string=appendix_template.render(pairs=pairs)).render()
            document = document.copy(document.pages + appendix.pages)
    catalog_equipment = listing.extra.get("catalog_equipment")
    catalog_equipment = [item for item in catalog_equipment if isinstance(item, str) and item.strip()] if isinstance(catalog_equipment, list) else []
    # Show each option only once, keeping catalogue provenance for the remainder.
    shown = {" ".join(item.removesuffix(" (по каталогу)").split()).casefold() for item in features}
    def remaining(items: list[str]) -> list[str]:
        result = []
        for item in items:
            value = " ".join(item.split())
            key = value.casefold()
            if value and key not in shown:
                shown.add(key)
                result.append(value)
        return result

    remaining_equipment = remaining(listing.equipment)
    remaining_catalog = remaining(catalog_equipment)
    if remaining_equipment or remaining_catalog:
        equipment_template = Environment(autoescape=True).from_string("""<!doctype html>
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
        appendix = HTML(string=equipment_template.render(equipment=remaining_equipment, catalog=remaining_catalog)).render()
        document = document.copy(document.pages + appendix.pages)
    return document.write_pdf()


async def prepare_offer(
    text: str, settings: Settings, vat: Decimal, markup: Decimal,
    *, report_progress: ReportProgress | None = None,
) -> PreparedOffer | None:
    async def report_stage(stage: OfferStage) -> None:
        if report_progress is not None:
            await report_progress(stage, None)

    await report_stage(OfferStage.EXTRACTING_REQUEST)
    try:
        client = leasing_client(settings)
        filters = await extract_request(text, client)
    except Exception as exc:
        raise OfferPreparationError("Не удалось извлечь параметры автомобиля из письма.") from exc
    if filters.max_mileage_km is None:
        filters = filters.model_copy(update={"max_mileage_km": 10_000})
    if filters.year_from is None and filters.year_to is None:
        filters = filters.model_copy(update={"year_from": datetime.now().year})
    log.info("Leasing request parsed")
    # Provider-side strict filters would discard partial matches and use the old pricing engine.
    search_filters = CarSearchFilters(
        brand=filters.brand, model=filters.model, countries=["RU"], limit=100,
        vehicle_condition=None if filters.vehicle_condition == "new" else filters.vehicle_condition,
        sort_by_price=True, year_from=filters.year_from, year_to=filters.year_to,
        search_colors=color_alternatives(filters.color),
        search_max_mileage_km=filters.max_mileage_km,
        engine_volume_cm3=filters.engine_volume_cm3, power_hp=filters.power_hp,
        fuel_type=filters.fuel_type, transmission=filters.transmission, drive=filters.drive,
        body_type=filters.body_type, steering_wheel=filters.steering_wheel, trim=filters.trim,
        search_recent_days=14, search_no_damage=True, search_in_stock=True,
    )
    configured = [name.strip().lower() for name in settings.enabled_providers.split(",")]
    names = list(dict.fromkeys(
        canonical for name in configured
        if (canonical := PROVIDER_ALIASES.get(name, name)) in RUSSIAN_PROVIDERS
    ))
    if not names:
        raise OfferPreparationError("Поиск недоступен. Ни одна площадка объявлений не настроена.")
    log.info("Leasing Russian providers: %s", names)
    log.info("Leasing marketplace filters: auto_ru_recent_days=%s no_damage=%s in_stock=%s; "
             "listings filtered by the marketplace are not individually visible",
             search_filters.search_recent_days, search_filters.search_no_damage, search_filters.search_in_stock)

    async def search(name: str) -> tuple[Provider, list[CarListing]]:
        provider = get_provider(name)
        provider_filters = search_filters
        model = (filters.model or "").replace(" ", "")
        badge = re.match(r"^(\d{3})(?=\s|$)", filters.modification or "")
        combined = re.fullmatch(r"([a-zA-Z]{2,})(\d{3})", model)
        if name == "drom" and re.fullmatch(r"[a-zA-Z]{2,}", model) and badge:
            provider_filters = provider_filters.model_copy(update={"model": model + badge[1]})
        elif name == "auto_ru" and combined:
            provider_filters = provider_filters.model_copy(update={"model": combined[1]})
        if name in {"drom", "auto_ru"} and (filters.year_from is not None or filters.year_to is not None):
            provider_filters = provider_filters.model_copy(update={
                "year_from": filters.year_from, "year_to": filters.year_to,
            })
        for attempt in range(2):
            try:
                found = await asyncio.wait_for(provider.search(provider_filters), timeout=130)
                break
            except (ProviderUnavailable, TimeoutError) as exc:
                if attempt or isinstance(exc, (ProviderAccessRestricted, ProviderRequestRejected)):
                    raise
                log.warning("Leasing provider %s failed temporarily; retrying search once", name)
                await asyncio.sleep(1)
        if name == "drom" and provider_filters.model != search_filters.model:
            alternate = provider_filters.model_copy(update={"model": search_filters.model})
            try:
                more = await asyncio.wait_for(provider.search(alternate), timeout=130)
                seen = {(item.source, item.external_id) for item in found}
                found.extend(item for item in more if (item.source, item.external_id) not in seen)
            except Exception:
                if not found:
                    raise
                log.warning("Additional model search failed for %s", name)
        return provider, found

    states = dict.fromkeys(names, ProviderSearchStatus.SEARCHING)
    progress_lock = asyncio.Lock()
    if report_progress is not None:
        await report_progress(OfferStage.SEARCHING, states.copy())

    async def search_with_progress(name: str) -> tuple[Provider, list[CarListing]] | Exception:
        try:
            result: tuple[Provider, list[CarListing]] | Exception = await search(name)
        except Exception as exc:
            result = exc
        if report_progress is not None:
            # The search tasks share the progress reporter's database session.
            async with progress_lock:
                states[name] = (
                    ProviderSearchStatus.FAILED if isinstance(result, Exception)
                    else ProviderSearchStatus.DONE
                )
                await report_progress(OfferStage.SEARCHING, states.copy())
        return result

    search_tasks = [asyncio.create_task(search_with_progress(name)) for name in names]
    await asyncio.gather(*search_tasks, return_exceptions=True)
    results = [task.result() for task in search_tasks]
    failed_sources = []
    for name, result in zip(names, results, strict=True):
        if isinstance(result, BaseException):
            log.warning("Leasing provider %s failed: %s", name, type(result).__name__)
            source = "Auto.ru" if name == "auto_ru" else "Дром"
            if isinstance(result, ProviderAccessRestricted):
                reason = "площадка ограничила доступ или запросила CAPTCHA"
            elif isinstance(result, (TimeoutError, httpx.TimeoutException)) or isinstance(
                result.__cause__, (TimeoutError, httpx.TimeoutException)
            ):
                reason = "площадка не ответила вовремя"
            elif isinstance(result, ProviderRequestRejected):
                reason = "площадка отклонила запрос"
            elif isinstance(result, ProviderUnavailable):
                reason = "площадка недоступна или её страницу не удалось прочитать"
            else:
                reason = "ошибка поиска на площадке"
            failed_sources.append(f"{source} — {reason}")
        else:
            log.info("Leasing provider %s returned %s listings", name, len(result[1]))
    successes = [result for result in results if isinstance(result, tuple)]
    if failed_sources:
        raise OfferPreparationError(
            f"Не удалось выполнить поиск объявлений ({', '.join(failed_sources)}). "
            "Сравнить цены и подготовить КП не получилось."
        )
    await report_stage(OfferStage.LOADING_LISTINGS)
    pending = []
    for provider, listings in successes:
        selected = 0
        for listing in prioritize_search_results(listings, filters):
            if selected >= 30:
                log.info("Leasing candidate source=%s id=%s url=%s not examined: "
                         "provider detail limit=30", listing.source, listing.external_id, listing.source_url)
                continue
            if listing.year is not None and (
                (filters.year_from is not None and listing.year < filters.year_from)
                or (filters.year_to is not None and listing.year > filters.year_to)
            ):
                log.info(
                    "Leasing candidate source=%s id=%s url=%s rejected before details: "
                    "year=%s requested=%s..%s",
                    listing.source, listing.external_id, listing.source_url, listing.year,
                    filters.year_from, filters.year_to,
                )
                continue
            pending.append((provider, listing))
            selected += 1
    semaphore = asyncio.Semaphore(3)

    async def detailed(provider: Provider, listing: CarListing) -> CarListing | None:
        try:
            for attempt in range(2):
                try:
                    async with semaphore:
                        detail = await asyncio.wait_for(
                            provider.get_listing(listing.external_id), timeout=45
                        )
                    break
                except (ProviderAccessRestricted, ProviderRequestRejected):
                    raise
                except (ProviderUnavailable, TimeoutError) as exc:
                    if attempt:
                        raise
                    log.warning("Leasing candidate source=%s id=%s url=%s detail fetch failed: "
                                "error=%s; retrying once",
                                listing.source, listing.external_id, listing.source_url,
                                type(exc).__name__)
                    await asyncio.sleep(1)
            if (detail.source, detail.external_id) != (listing.source, listing.external_id):
                log.warning("Leasing candidate source=%s id=%s url=%s rejected: detail identity mismatch "
                            "source=%s id=%s", listing.source, listing.external_id, listing.source_url,
                            detail.source, detail.external_id)
                return None
            return CarListing.model_validate(
                merge_listing_data(listing.model_dump(mode="json"), detail.model_dump(mode="json"))
            )
        except Exception as exc:
            log.warning("Leasing candidate source=%s id=%s url=%s rejected: detail unavailable error=%s",
                        listing.source, listing.external_id, listing.source_url, type(exc).__name__)
            return None

    details = await asyncio.gather(*(detailed(provider, listing) for provider, listing in pending))
    if pending and not any(listing is not None for listing in details):
        raise OfferPreparationError(
            "Поиск нашёл объявления, но не удалось загрузить их карточки для подготовки КП."
        )
    await report_stage(OfferStage.ANALYZING_LISTINGS)
    detail_count = sum(item is not None for item in details)
    unique = {(listing.source, listing.external_id): listing for listing in details if listing is not None}

    analysis_minima: dict[tuple[str, bool], Decimal] = {}
    for listing in unique.values():
        complete = score_listing(listing, filters) is not None
        price = final_price(LeasingCandidate(listing, listing_vat(listing), Decimal(0)), vat, markup)
        key = (listing.source, complete)
        analysis_minima[key] = min(analysis_minima.get(key, price), price)

    def analysis_priority(listing: CarListing) -> tuple:
        complete = score_listing(listing, filters) is not None
        candidate = LeasingCandidate(listing, listing_vat(listing), Decimal(0))
        price = final_price(candidate, vat, markup)
        use_color = use_default_color_priority(filters)
        within = use_color and price <= analysis_minima[(listing.source, complete)] + POPULAR_COLOR_PREMIUM_RUB
        return (not complete, not within if use_color else False, color_priority(listing, within),
                price, listing.source, listing.external_id)

    ranked = sorted(unique.values(), key=analysis_priority)
    counts: dict[str, int] = {}
    shortlist = []
    skipped = []
    for listing in ranked:
        if counts.get(listing.source, 0) < 5:
            shortlist.append(listing)
            counts[listing.source] = counts.get(listing.source, 0) + 1
        else:
            skipped.append(listing)
    for listing in skipped:
        log.info("Leasing candidate source=%s id=%s url=%s not examined: "
                 "description analysis limit=5 per source", listing.source, listing.external_id, listing.source_url)
    log.info("Leasing shortlist: candidates=%s selected=%s (max 5 per source)", len(unique), len(shortlist))
    analysis_limit = asyncio.Semaphore(3)
    analysis_client = leasing_client(settings.model_copy(update={
        "codex_timeout_seconds": max(settings.codex_timeout_seconds, 90),
    }))

    async def analyze_detail(listing: CarListing | None) -> CarListing | None:
        if listing is None or not listing.description_original.strip():
            return listing
        try:
            async with analysis_limit:
                result, _ = await asyncio.wait_for(
                    analyze_listing(listing, analysis_client),
                    timeout=max(settings.codex_timeout_seconds, 90) + 5,
                )
            evidence = result.extra.get("codex_listing_evidence")
            log.info("Leasing description analysis source=%s id=%s evidence=%s equipment=%s",
                     listing.source, listing.external_id,
                     len(evidence) if isinstance(evidence, dict) else 0,
                     len(result.equipment))
            return result
        except Exception as exc:
            log.warning("Leasing description analysis failed source=%s id=%s error=%s; "
                        "using parsed listing", listing.source, listing.external_id, type(exc).__name__)
            return listing

    details = await asyncio.gather(*(analyze_detail(listing) for listing in shortlist))
    candidates = []
    criteria = ("brand", "model", "modification", "trim", "city", "year_from", "year_to",
                "engine_volume_cm3", "fuel_type", "transmission", "drive", "body_type", "steering_wheel", "color", "power_hp", "vehicle_condition",
                "max_mileage_km")
    rejected = {key: 0 for key in criteria}
    for detail_listing in details:
        if detail_listing is None:
            continue
        listing = detail_listing
        score = score_listing(listing, filters)
        if score is None:
            reasons = []
            if listing.demonstration:
                reasons.append("demonstration=True")
            if listing.currency != "RUB":
                reasons.append(f"currency={listing.currency!r} (expected RUB)")
            if listing.price <= 0:
                reasons.append(f"price={listing.price} (must be positive)")
            # Isolate each criterion only when the unconditional checks pass.
            # Otherwise every isolated check would appear to fail for the same reason.
            if reasons:
                log.info("Leasing candidate source=%s id=%s url=%s rejected: %s",
                         listing.source, listing.external_id, listing.source_url, reasons)
                continue
            for key in criteria:
                if (key == "max_mileage_km" and listing.mileage_km is None
                        and filters.vehicle_condition == "new"
                        and listing.extra.get("vehicle_condition") == "new"):
                    continue
                if getattr(filters, key) is not None:
                    only = filters.model_copy(update={
                        name: (getattr(filters, name) if name == key else None)
                        for name in criteria
                    })
                    if score_listing(listing, only) is None:
                        rejected[key] += 1
                        reasons.append(key)
            log.info("Leasing candidate source=%s id=%s url=%s rejected: %s",
                     listing.source, listing.external_id, listing.source_url, reasons)
            continue
        if filters.vehicle_condition == "new" and listing.mileage_km is not None:
            listing = listing.model_copy(update={"extra": {
                **listing.extra, "considered_new_by_mileage": True,
            }})
        item = LeasingCandidate(listing, listing_vat(listing), score)
        total = final_price(item, vat, markup)
        within_budget = filters.budget_rub is None or total <= filters.budget_rub
        log.info("Leasing candidate source=%s id=%s url=%s score=%s price=%s "
                 "vat=%s final_price=%s eligible=%s",
                 listing.source, listing.external_id, listing.source_url, score, listing.price,
                 item.vat, total, within_budget)
        if within_budget:
            candidates.append(item)
        else:
            log.info("Leasing candidate source=%s id=%s url=%s rejected: "
                     "final price exceeds budget", listing.source, listing.external_id, listing.source_url)
    log.info(
        "Leasing search: providers=%s listings=%s details=%s eligible=%s",
        len(successes), len(pending), detail_count, len(candidates),
    )
    log.info("Leasing rejection counts by criterion: %s", rejected)
    had_candidates = bool(candidates)
    missing_equipment = False
    refreshed: set[tuple[str, str]] = set()
    providers_by_source = {name: result[0] for name, result in zip(names, results, strict=True)
                           if isinstance(result, tuple)}
    while candidates:
        chosen = select_candidate(candidates, vat_rate=vat, markup=markup,
                                  prefer_default_colors=use_default_color_priority(filters))
        if chosen is None:
            break
        identity = (chosen.listing.source, chosen.listing.external_id)
        provider = providers_by_source.get(chosen.listing.source)
        if identity not in refreshed and provider is not None:
            refreshed.add(identity)
            fresh = await detailed(provider, chosen.listing)
            if fresh is None:
                candidates.remove(chosen)
                continue
            fresh = await analyze_detail(fresh)
            score = score_listing(fresh, filters) if fresh is not None else None
            candidates.remove(chosen)
            if fresh is not None and score is not None:
                updated = LeasingCandidate(fresh, listing_vat(fresh), score)
                if filters.budget_rub is None or final_price(updated, vat, markup) <= filters.budget_rub:
                    candidates.append(updated)
            continue
        log.info("Leasing selected source=%s id=%s score=%s final_price=%s",
                 chosen.listing.source, chosen.listing.external_id, chosen.score,
                 final_price(chosen, vat, markup))
        features = proposal_features(chosen.listing)
        catalog = chosen.listing.extra.get("catalog_equipment")
        has_catalog = isinstance(catalog, list) and any(
            isinstance(item, str) and f"{item.strip()} (по каталогу)" in features for item in catalog
        )
        if not has_catalog and not any(item.strip() in features for item in chosen.listing.equipment if item.strip()):
            log.warning("Leasing candidate source=%s id=%s url=%s cannot prepare offer: "
                        "equipment list unavailable", chosen.listing.source,
                        chosen.listing.external_id, chosen.listing.source_url)
            missing_equipment = True
            candidates.remove(chosen)
            continue
        await report_stage(OfferStage.PREPARING_PHOTOS)
        try:
            selected_photos = await prepare_reviewed_photos(chosen.listing.photos, photo_client(settings))
        except Exception as exc:
            log.warning("Leasing candidate source=%s id=%s url=%s photo processing failed error=%s",
                        chosen.listing.source, chosen.listing.external_id,
                        chosen.listing.source_url, type(exc).__name__)
            raise OfferPreparationError("Не удалось обработать фотографии автомобиля.") from exc
        log.info("Leasing proposal photos: source=%s available=%s of %s",
                 chosen.listing.source, sum(photo is not None for photo in selected_photos), len(selected_photos))
        if not selected_photos or not selected_photos[0]:
            diagnostics = selected_photos.diagnostics if isinstance(selected_photos, ReviewedPhotos) else {}
            log.warning("Leasing candidate source=%s id=%s url=%s rejected: "
                        "no verified front photo; photo_diagnostics=%s",
                        chosen.listing.source, chosen.listing.external_id,
                        chosen.listing.source_url, diagnostics)
            candidates.remove(chosen)
            if candidates:
                await report_stage(OfferStage.ANALYZING_LISTINGS)
            continue
        await report_stage(OfferStage.CREATING_PDF)
        try:
            pdf = await asyncio.to_thread(
                render_offer, chosen, final_price(chosen, vat, markup), selected_photos
            )
        except Exception as exc:
            raise OfferPreparationError("Не удалось сформировать PDF коммерческого предложения.") from exc
        return PreparedOffer(pdf=pdf, listing_url=chosen.listing.source_url or None)
    if had_candidates:
        if missing_equipment:
            raise OfferPreparationError("Не удалось получить сведения об оснащении подходящих автомобилей.")
        raise OfferPreparationError("Не найдено подходящее объявление с проверенным основным фото.")
    return None
