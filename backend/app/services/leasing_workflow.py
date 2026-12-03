"""Search and prepare one leasing offer for an incoming email."""

import asyncio
import io
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from jinja2 import Environment, StrictUndefined, select_autoescape
from weasyprint import HTML, default_url_fetcher

from app.core.config import Settings
from app.documents.photos import proposal_photo
from app.domain.listing_data import merge_listing_data
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import color_alternatives
from app.llm.leasing import extract_request, leasing_client, photo_client
from app.llm.listing_analysis import analyze_listing
from app.providers.base import Provider
from app.providers.registry import get_provider
from app.services.leasing_selection import (
    LeasingCandidate,
    VatStatus,
    apply_new_car_mileage_limit,
    final_price,
    listing_vat,
    score_listing,
    select_candidate,
)
from app.services.photo_review import prepare_reviewed_photos

log = logging.getLogger(__name__)
STANDARD = Path(__file__).resolve().parents[3] / "vendor" / "ast-kp-standard"
RUSSIAN_PROVIDERS = frozenset({"auto_ru", "drom"})
PROVIDER_ALIASES = {"auto.ru": "auto_ru", "autoru": "auto_ru"}


@dataclass(frozen=True)
class PreparedOffer:
    pdf: bytes
    listing_url: str | None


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
    """Select a short, sourced summary; the full seller list is shown separately."""
    attrs = listing.extra.get("attributes")
    drive = str(attrs.get("Привод", "")) if isinstance(attrs, dict) else ""
    result = ["Полный привод"] if drive.casefold().strip() in {"полный", "4wd", "awd"} else []
    technical = re.compile(r"подвеск|кол[её]сн\w*\s+баз|топливн\w*\s+бак|"
                           r"\b\d+\s+мест(?:а)?\b|\bмест\s*:\s*\d+", re.IGNORECASE)
    items = list(dict.fromkeys(item.strip() for item in listing.equipment
                               if item.strip() and not technical.search(item)))
    preferences = (
        r"цифров\w*\s+(?:панел\w*|прибор\w*)|виртуальн\w*\s+(?:панел\w*|прибор\w*|cockpit)|virtual\s+cockpit",
        r"мультимеди\w*.*(?:экран|диспле|систем)|(?:экран|диспле\w*).*(?:мультимеди|сенсор)|сенсорн\w*\s+(?:экран|диспле)",
        r"многофункциональн\w*\s+рул|мультирул",
        r"панорам|sky\s*lounge", r"камер\w*.*(?:360|кругов)|кругов\w*\s+обзор",
        r"массаж.*сиден|сиден\w*.*массаж", r"вентиляц\w*.*сиден|сиден\w*.*вентиляц",
        r"подогрев.*сиден|обогрев.*сиден|сиден\w*.*подогрев", r"автодоводчик|доводчик",
        r"адаптивн.*круиз", r"проекцион.*дисплей|проекц\w*\s+на\s+лобов",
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
    return result[:6]


def prioritize_search_results(
    listings: list[CarListing], filters: CarSearchFilters,
) -> list[CarListing]:
    """Check complete matches first; keep incomplete summaries eligible for detail lookup."""
    modification = CarSearchFilters(modification=filters.modification) if filters.modification else None
    return sorted(listings, key=lambda listing: (
        score_listing(listing, filters) is None,
        modification is not None and score_listing(listing, modification) is None,
        listing.price if listing.price > 0 else Decimal("Infinity"),
    ))


def render_offer(
    candidate: LeasingCandidate, total: Decimal, images: list[bytes | None] | None = None,
) -> bytes:
    """Render a preliminary A4 PDF, using only packaged local resources."""
    listing = candidate.listing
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
    is_new_without_mileage = listing.mileage_km == 0 and listing.extra.get("vehicle_condition") == "new"
    fuel = {
        "petrol": "Бензин", "diesel": "Дизель", "hybrid": "Гибрид", "electric": "Электро",
    }.get(listing.fuel_type or "", listing.fuel_type or "Не указано")
    color = {
        "black": "Чёрный", "white": "Белый", "grey": "Серый", "silver": "Серебристый",
        "blue": "Синий", "red": "Красный", "green": "Зелёный", "brown": "Коричневый",
        "beige": "Бежевый", "yellow": "Жёлтый", "orange": "Оранжевый",
    }.get(listing.color or "", listing.color or "Не указан")
    data = json.loads((STANDARD / "data" / "quote.example.json").read_text())
    data.update({key: "—" for key in data})
    data.update(
        {
            "MAKE": listing.brand,
            "MODEL_MAIN": listing.model,
            "MODEL_SUFFIX": "",
            "YEAR": str(listing.year or "—"),
            "MILEAGE": ("Новый" if is_new_without_mileage else
                        f"{listing.mileage_km:,}".replace(",", " ")
                        if listing.mileage_km is not None else "—"),
            "MILEAGE_UNIT": "км" if listing.mileage_km is not None and not is_new_without_mileage else "",
            "MILEAGE_STYLE": "mileage-new" if is_new_without_mileage else "",
            "DELIVERY_SHORT": "РФ" if listing.country == "RU" else listing.country,
            "DELIVERY_UNIT": listing.city or "",
            "CLIENT_PRICE": f"{total:,.0f}".replace(",", " ") + " ₽",
            "PRICE_LABEL": "Предварительная цена",
            "PRICE_INCLUDES": ("Расчётная цена с НДС" if candidate.vat != VatStatus.UNKNOWN
                               else "НДС в объявлении не подтверждён"),
            "TRIM": str(listing.extra.get("equipment_display") or ""),
            "FUEL_DRIVE": f"{fuel} · {drive}" if drive else fuel,
            "BODY_INTERIOR": str(attributes.get("Кузов") or "Не указан"),
            "STEERING": str(attributes.get("Руль") or attributes.get("Расположение руля")
                            or "Не указан"),
            "COLOR": color,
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
            "BRAND_SUBTITLE": ("Авто с НДС" if candidate.vat != VatStatus.UNKNOWN
                               else "НДС требует подтверждения"),
            "QUOTE_ID": "Предварительное",
            "DATE": datetime.now().strftime("%d.%m.%Y"),
            "COMPANY_NAME": "АСТ",
            "TAGLINE": "Автомобиль по данным объявления",
            "FOOTNOTE": "Черновик: наличие, характеристики и условия требуют подтверждения.",
            "PHOTO_CAPTION": "Фото из объявления, принадлежность автомобилю не подтверждена"
            if any(images)
            else "Фото не предоставлено",
            "REVISION_LABEL": "АСТ 1.0.0-rc3",
            "VALID_UNTIL": "по согласованию",
            "PRICE_NOTE": "Условия уточняются",
            "DELIVERY_DETAILS": "По согласованию",
            "PAYMENT_TERMS": "По согласованию",
            "DOCUMENTS": "По согласованию",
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
                           or listing.extra.get("considered_new_by_mileage") is True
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
    for index in range(1, 7):
        data[f"FEATURE_{index}"] = ""
    for index, feature in enumerate(proposal_features(listing), 1):
        data[f"FEATURE_{index}"] = feature
    template = Environment(autoescape=select_autoescape(default=True), undefined=StrictUndefined)
    source = (STANDARD / "templates" / "a4.html").read_text()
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
    for index in range(1, 7):
        key = f"FEATURE_{index}"
        source = source.replace("<li>{{" + key + "}}</li>",
                                "{% if " + key + " %}<li>{{" + key + "}}</li>{% endif %}")
    source = source.replace('{{MILEAGE}}<small>км</small>',
                            '{{MILEAGE}}<small>{{MILEAGE_UNIT}}</small>')
    source = source.replace('<div class="k">{{MILEAGE}}',
                            '<div class="k {{MILEAGE_STYLE}}">{{MILEAGE}}')
    source = source.replace('<div class="t">Срок поставки</div>', '')
    source = source.replace('<div class="trim">{{TRIM}}</div>',
                            '{% if TRIM %}<div class="trim">{{TRIM}}</div>{% endif %}')
    source = source.replace('<dt>Комплектация</dt><dd>{{TRIM}}</dd>',
                            '{% if TRIM %}<dt>Комплектация</dt><dd>{{TRIM}}</dd>{% endif %}')
    source = source.replace(
        '<div class="st"><div class="k">{{DELIVERY_SHORT}}',
        '<div class="st city-stat"><div class="k">{{DELIVERY_SHORT}}',
    )
    html = template.from_string(source).render(**data)
    # WeasyPrint handles the original flex layout differently from a browser.
    # Keep the text in the dark area and render the tags without overlapping.
    html = html.replace(
        "</style>",
        ".hx{width:48mm}.tag{max-width:46mm}.chips{display:block}"
        f".hx .model{{font-size:{45 if len(listing.model) <= 4 else 30 if len(listing.model) <= 9 else 23}pt}}"
        ".chips span{display:inline-block;margin:0 1mm 1mm 0}"
        ".st .k.mileage-new{font-size:13pt}"
        ".city-stat .k{line-height:1.2;overflow-wrap:anywhere}"
        ".city-stat .k small{display:block;margin:1mm 0 0;font-size:7pt;line-height:1.15;"
        "overflow-wrap:anywhere}</style>",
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
    if listing.equipment:
        equipment_template = Environment(autoescape=True).from_string("""<!doctype html>
            <html lang="ru"><head><meta charset="utf-8"><style>
            @page { size: A4; margin: 15mm; }
            body { font-family: sans-serif; font-size: 9pt; color: #111318; }
            h1 { font-size: 17pt; margin: 0 0 4mm; }
            p { color: #5b626b; margin: 0 0 6mm; }
            li { padding: 1.4mm 0; break-inside: avoid; }
            </style></head><body><h1>Оснащение по объявлению</h1>
            <p>Данные из описания продавца; комплектация требует подтверждения.</p>
            <ul>{% for item in equipment %}<li>{{ item }}</li>{% endfor %}</ul></body></html>""")
        appendix = HTML(string=equipment_template.render(equipment=listing.equipment[:60])).render()
        document = document.copy(document.pages + appendix.pages)
    return document.write_pdf()


async def prepare_offer(
    text: str, settings: Settings, vat: Decimal, markup: Decimal
) -> PreparedOffer | None:
    client = leasing_client(settings)
    filters = apply_new_car_mileage_limit(await extract_request(text, client))
    log.info("Leasing request filters: %s", filters.model_dump(exclude_none=True))
    # Provider-side strict filters would discard partial matches and use the old pricing engine.
    search_filters = CarSearchFilters(
        brand=filters.brand, model=filters.model, countries=["RU"], limit=100,
        vehicle_condition=None if filters.vehicle_condition == "new" else filters.vehicle_condition,
        sort_by_price=True,
        search_colors=color_alternatives(filters.color),
    )
    configured = [name.strip().lower() for name in settings.enabled_providers.split(",")]
    names = list(dict.fromkeys(
        canonical for name in configured
        if (canonical := PROVIDER_ALIASES.get(name, name)) in RUSSIAN_PROVIDERS
    ))
    if not names:
        raise RuntimeError("No Russian leasing search providers are enabled")
    log.info("Leasing Russian providers: %s", names)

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
        found = await asyncio.wait_for(provider.search(provider_filters), timeout=130)
        if name == "drom" and provider_filters.model != search_filters.model:
            alternate = provider_filters.model_copy(update={"model": search_filters.model})
            try:
                more = await asyncio.wait_for(provider.search(alternate), timeout=130)
                seen = {(item.source, item.external_id) for item in found}
                found.extend(item for item in more if (item.source, item.external_id) not in seen)
            except Exception:
                if not found:
                    raise
                log.warning("Additional model search failed for %s", name, exc_info=True)
        return provider, found

    results = await asyncio.gather(*(search(name) for name in names), return_exceptions=True)
    for name, result in zip(names, results, strict=True):
        if isinstance(result, BaseException):
            log.warning("Leasing provider %s failed: %s", name, result)
        else:
            log.info("Leasing provider %s returned %s listings", name, len(result[1]))
    successes = [result for result in results if isinstance(result, tuple)]
    if not successes:
        raise RuntimeError("All search providers failed")
    pending = []
    for provider, listings in successes:
        selected = 0
        for listing in prioritize_search_results(listings, filters):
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
            if selected >= 30:
                break
    semaphore = asyncio.Semaphore(3)

    async def detailed(provider: Provider, listing: CarListing) -> CarListing | None:
        try:
            async with semaphore:
                detail = await asyncio.wait_for(
                    provider.get_listing(listing.external_id), timeout=45
                )
            if (detail.source, detail.external_id) != (listing.source, listing.external_id):
                log.warning("Leasing candidate source=%s id=%s: detail identity mismatch "
                            "source=%s id=%s", listing.source, listing.external_id,
                            detail.source, detail.external_id)
                return None
            return CarListing.model_validate(
                merge_listing_data(listing.model_dump(mode="json"), detail.model_dump(mode="json"))
            )
        except Exception as exc:
            log.warning("Leasing candidate source=%s id=%s: detail unavailable: %s",
                        listing.source, listing.external_id, type(exc).__name__)
            return None

    details = await asyncio.gather(*(detailed(provider, listing) for provider, listing in pending))
    if pending and not any(listing is not None for listing in details):
        raise RuntimeError("Unable to load candidate listing details")
    now = datetime.now(UTC)
    detail_count = sum(item is not None for item in details)
    unique = {(listing.source, listing.external_id): listing for listing in details if listing is not None}

    def is_recent(listing: CarListing) -> bool:
        return listing.published_at is not None and now - timedelta(days=14) <= listing.published_at <= now

    def analysis_priority(listing: CarListing) -> tuple:
        complete = score_listing(listing, filters) is not None
        candidate = LeasingCandidate(listing, listing_vat(listing), Decimal(0))
        return (not complete, not is_recent(listing), final_price(candidate, vat, markup), listing.source,
                listing.external_id)

    shortlist = sorted(unique.values(), key=analysis_priority)[:5]
    log.info("Leasing shortlist: candidates=%s selected=%s (max 5)", len(unique), len(shortlist))
    analysis_limit = asyncio.Semaphore(3)

    async def analyze_detail(listing: CarListing | None) -> CarListing | None:
        if listing is None or not listing.description_original.strip():
            return listing
        try:
            async with analysis_limit:
                result, _ = await asyncio.wait_for(analyze_listing(listing, client), timeout=90)
            evidence = result.extra.get("codex_listing_evidence")
            log.info("Leasing description analysis source=%s id=%s evidence=%s equipment=%s",
                     listing.source, listing.external_id,
                     list(evidence) if isinstance(evidence, dict) else [],
                     len(result.equipment))
            return result
        except Exception as exc:
            log.warning("Leasing description analysis failed source=%s id=%s error=%s; "
                        "using parsed listing", listing.source, listing.external_id, type(exc).__name__)
            return listing

    details = await asyncio.gather(*(analyze_detail(listing) for listing in shortlist))
    candidates = []
    criteria = ("brand", "model", "modification", "city", "year_from", "year_to",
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
                        listing_key = {"year_from": "year", "year_to": "year",
                                       "max_mileage_km": "mileage_km"}.get(key, key)
                        actual = getattr(listing, listing_key, None)
                        if key == "modification":
                            actual = {"title": listing.title, "model": listing.model,
                                      "equipment_display": listing.extra.get("equipment_display")}
                        elif key == "engine_volume_cm3":
                            actual = {
                                "engine_volume_cm3": actual,
                                "engine_volume_display": listing.extra.get("engine_volume_display"),
                            }
                        elif key == "vehicle_condition":
                            actual = listing.extra.get("vehicle_condition")
                        elif key in {"drive", "body_type", "steering_wheel"}:
                            attrs = listing.extra.get("attributes")
                            label = {"drive": "Привод", "body_type": "Кузов", "steering_wheel": "Руль"}[key]
                            actual = attrs.get(label) if isinstance(attrs, dict) else None
                        reasons.append(
                            f"{key}: requested={getattr(filters, key)!r}, actual={actual!r}"
                        )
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
                 "vat=%s final_price=%s budget=%s eligible=%s",
                 listing.source, listing.external_id, listing.source_url, score, listing.price,
                 item.vat, total, filters.budget_rub, within_budget)
        if within_budget:
            candidates.append(item)
    log.info(
        "Leasing search: providers=%s listings=%s details=%s eligible=%s",
        len(successes), len(pending), detail_count, len(candidates),
    )
    log.info("Leasing rejection counts by criterion: %s", rejected)
    if not candidates and any(isinstance(result, BaseException) for result in results):
        raise RuntimeError("No eligible listings; at least one search provider failed")
    had_candidates = bool(candidates)
    while candidates:
        recent_candidates = [item for item in candidates if is_recent(item.listing)]
        chosen = select_candidate(recent_candidates or candidates, vat_rate=vat, markup=markup)
        if chosen is None:
            break
        log.info("Leasing selected source=%s id=%s score=%s final_price=%s",
                 chosen.listing.source, chosen.listing.external_id, chosen.score,
                 final_price(chosen, vat, markup))
        selected_photos = await prepare_reviewed_photos(chosen.listing.photos, photo_client(settings))
        log.info("Leasing proposal photos: source=%s available=%s of %s",
                 chosen.listing.source, sum(photo is not None for photo in selected_photos), len(selected_photos))
        if not selected_photos or not selected_photos[0]:
            log.warning("Leasing candidate source=%s id=%s rejected: no verified front photo",
                        chosen.listing.source, chosen.listing.external_id)
            candidates.remove(chosen)
            continue
        pdf = await asyncio.to_thread(
            render_offer, chosen, final_price(chosen, vat, markup), selected_photos
        )
        return PreparedOffer(pdf=pdf, listing_url=chosen.listing.source_url or None)
    if had_candidates:
        raise RuntimeError("Не найдено подходящее объявление с проверенным основным фото")
    return None
