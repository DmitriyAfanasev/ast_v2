"""Перевод профиля в формат парсеров и проверяемые признаки карточки."""

import re
from datetime import datetime

from app.domain.generation_catalog import model_generations
from app.domain.generations import matches_generation
from app.domain.listing_data import LISTING_IN_STOCK_FIELD
from app.domain.mercedes import s_class_long_confirmed
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_exclusions import SELLER_NAME_FIELD
from app.domain.taxonomy import restyling_from_label
from app.domain.trim import trim_name
from app.domain.vehicle_request import engine_volume, generation_labels, matches_model_year
from app.providers.model_identity import catalog_listing_model, resolve_catalog_model
from app.quotes.links import resolve_link
from app.ready.models import MAX_CARD_OPTIONS, Card, Profile, key
from app.services.leasing_selection import listing_vat


def search_filters(profile: Profile, city: str, limit: int) -> CarSearchFilters:
    """Сохраняет обязательные условия и привязывает только заявленное поколение."""
    common = profile.model_dump(include=set(CarSearchFilters.model_fields))
    filters = CarSearchFilters.model_validate(
        {
            **common,
            "countries": ["RU"],
            "currency": "RUB",
            "sort_by_price": True,
            "city": city or None,
            "limit": limit,
            "search_colors": list(profile.colors),
            "search_max_mileage_km": profile.max_mileage_km,
            "search_recent_days": profile.recent_days,
            "search_in_stock": profile.in_stock,
            "search_no_damage": profile.no_damage,
        }
    )
    for generation in model_generations(profile.brand, profile.model):
        code = (profile.generation or "").upper()
        if code in generation.codes or (
            not code and generation.number == profile.generation_number
        ):
            filters = filters.with_generation(generation, body_code=code or None)
            break
    return resolve_catalog_model(filters)


def clean(value: object) -> str | None:
    """Ограничивает текст длиной поля и исключает контактные данные."""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text or len(text) > 120 or re.search(r"@|https?://|(?:\d[\s()+-]*){10}", text, re.I):
        return None
    return text


def attributes(listing: CarListing) -> dict[str, str]:
    """Оставляет только текстовые признаки текущего объявления."""
    raw = listing.extra.get("attributes")
    if not isinstance(raw, dict):
        return {}
    return {key(k): v for k, value in raw.items() if (v := clean(value))}


def availability(listing: CarListing, text: str) -> bool | None:
    """Не считает отсутствие предупреждения подтверждением наличия."""
    flag = listing.extra.get(LISTING_IN_STOCK_FIELD)
    offer = listing.originals.get("offers", listing.originals)
    state = (
        key(str(offer.get("availability", ""))).rsplit("/", 1)[-1]
        if isinstance(offer, dict)
        else ""
    )
    if flag is False or state in {"outofstock", "soldout", "preorder", "backorder", "discontinued"}:
        return False
    if re.search(
        r"\b(?:продан[аоы]?|нет в наличии|не в наличии|под заказ|на заказ|в пути|будет в наличии)\b",
        text,
    ):
        return False
    if flag is True or state == "instock" or re.search(r"\bв наличии\b", text):
        return True
    return None


def damage(text: str) -> bool | None:
    """Различает подтверждение состояния и неопределённые данные."""
    good = r"\b(?:не бит(?:ый|ая|а)?|без дтп|без аварий|не требует ремонта|без повреждений)\b"
    if re.search(
        r"\b(?:битый|битая|аварийн\w*|требует ремонта|после дтп)\b", re.sub(good, "", text)
    ):
        return True
    if re.search(good, text):
        return False
    return None


def customs(text: str) -> bool | None:
    """Сохраняет неизвестный таможенный статус без допущений по стране продавца."""
    if re.search(
        r"\b(?:не ?растамож\w*|без растаможки|пошлина не уплачена|"
        r"растаможен[аоы]?\s*[:—-]?\s*(?:нет|неизвестно))\b",
        text,
    ):
        return False
    if re.search(
        r"\b(?:растаможен[аоы]?|растаможка пройдена|пошлина уплачена|"
        r"тамож\w* (?:очистка пройдена|платежи (?:оплачены|уплачены))|"
        r"(?:э?птс|птс) (?:рф|россия)|российский э?птс)\b",
        text,
    ):
        return True
    return None


def price_type(text: str) -> str:
    """Отсекает авансы, платежи и цены с обязательными условиями."""
    if re.search(
        r"\b(?:аванс|первоначальный взнос|ежемесячн\w* платеж|переуступк\w*|"
        r"в месяц|при (?:покупке в |оформлении )?(?:кредит\w*|трейд[\s-]?ин\w*|trade[\s-]?in)|"
        r"цен[аы] (?:только |с учетом скидки )?(?:в кредит|по кредиту|с учетом выгод\w*))\b",
        text,
    ):
        return "conditional"
    return "full"


def version(
    listing: CarListing,
    filters: CarSearchFilters,
) -> tuple[str | None, int | None, str | None]:
    """Требует фактическое подтверждение индекса кузова и модификации."""
    labels = " ".join(generation_labels(listing))
    codes = {
        c
        for g in model_generations(listing.brand, catalog_listing_model(listing))
        for c in g.codes
        if re.search(rf"(?<!\w){re.escape(c)}(?!\w)", labels, re.I)
    }
    number = (
        filters.generation.number
        if filters.generation and matches_generation(listing, filters)
        else None
    )
    wanted = filters.modification
    modification = None
    if wanted:
        pattern = r"[\s-]*".join(re.escape(s) for s in wanted.split())
        if re.search(rf"(?<!\w){pattern}(?!\w)", labels + " " + trim_name(listing), re.I):
            modification = wanted
        elif (
            wanted.casefold() == "long"
            and listing.brand == "Mercedes-Benz"
            and s_class_long_confirmed(listing)
        ):
            modification = wanted
    return next(iter(codes)) if len(codes) == 1 else None, number, modification


def catalog_trim(listing: CarListing) -> str | None:
    """Извлекает комплектацию без соседних параметров Автоники и повторов кузова."""
    value = trim_name(listing)
    if value.startswith("{"):
        match = re.search(
            r'(?:^|[,{])\s*["\']?комплектация["\']?\s*:\s*([^{}]+?)(?=,\s*[^,:{}]+:|})',
            value,
            re.I,
        )
        value = match[1].strip(" \"'") if match else ""
    if listing.model == "Cayenne Coupe" and key(value) in {"coupe", "coupé", "купе"}:
        return None
    return clean(value)


def as_card(listing: CarListing, filters: CarSearchFilters, now: datetime) -> Card:
    """Переносит проверенные признаки без текста продавца и содержимого исходной страницы."""
    source, url = resolve_link(listing.source_url or "")
    if source != listing.source or listing.demonstration:
        raise ValueError("Карточка не относится к выдаче")
    attrs = attributes(listing)
    text = key(
        " ".join(
            [listing.title, listing.description_original, *(f"{k} {v}" for k, v in attrs.items())]
        )
    )
    generation, number, modification = version(listing, filters)
    restyling = restyling_from_label(" ".join(generation_labels(listing)))
    equipment = listing.extra.get("catalog_equipment")
    options = [*listing.equipment, *(equipment if isinstance(equipment, list) else [])]
    condition = listing.extra.get("vehicle_condition")
    damaged = damage(text)
    if damaged is None and listing.extra.get("avtonika_damaged") is False:
        damaged = False
    vin = (listing.vin or attrs.get("vin", "")).upper()
    return Card(
        brand=listing.brand,
        model=catalog_listing_model(listing),
        generation=generation,
        generation_number=number,
        modification=modification,
        restyling=restyling if isinstance(restyling, int) else None,
        model_year=filters.model_year if matches_model_year(listing, filters) else None,
        year=listing.year,
        external_id=listing.external_id,
        url=url,
        city=clean(listing.city),
        observed=now,
        published=listing.published_at,
        mileage=listing.mileage_km,
        color=clean(listing.color),
        interior=attrs.get("цвет салона") or attrs.get("цвет обивки"),
        fuel_type=listing.fuel_type,
        transmission=listing.transmission,
        power_hp=listing.power_hp,
        drive=attrs.get("привод"),
        body_type=attrs.get("кузов") or attrs.get("тип кузова"),
        steering_wheel=attrs.get("руль"),
        engine_volume_cm3=engine_volume(listing),
        trim=catalog_trim(listing),
        vehicle_condition="new" if condition == "new" else "used" if condition == "used" else None,
        vin=vin if re.fullmatch("[A-HJ-NPR-Z0-9]{17}", vin) else None,
        price=listing.price or None,
        price_type=price_type(text),
        currency=listing.currency,
        country=listing.country,
        seller=clean(listing.extra.get(SELLER_NAME_FIELD)),
        vat=listing_vat(listing),
        status="active",
        in_stock=availability(listing, text),
        damaged=damaged,
        cleared=customs(text),
        equipment=list(dict.fromkeys(v for option in options if (v := clean(option))))[
            :MAX_CARD_OPTIONS
        ],
    )
