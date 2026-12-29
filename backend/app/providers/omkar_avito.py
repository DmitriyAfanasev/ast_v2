"""Проверка полных карточек Omkar Cloud для почтового поиска Авито."""

import logging
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, JsonValue, TypeAdapter, ValidationError

from app.domain.errors import InvalidListing, ListingExcluded
from app.domain.listing_data import LISTING_IN_STOCK_FIELD
from app.domain.location import AVITO_ADDRESS_FIELD
from app.domain.publication import parse_publication_date
from app.domain.schemas import CarListing
from app.domain.seller_exclusions import SELLER_NAME_FIELD
from app.parsers.avito import avito_image_url, search_identity, validate_listing_url
from app.parsers.base import avito_description_equipment, extract_vehicle_facts, mask_contacts
from app.parsers.location import parse_city
from app.parsers.seller import record_seller_type
from app.providers.avito_catalog import avito_listing_model
from app.providers.base import ProviderRequestRejected

log = logging.getLogger(__name__)
_ROWS = TypeAdapter(list[JsonValue])
_LETTERS = str.maketrans("abcehkmoptxy", "авсенкмортху")
_CONTEXT = {
    "Обогрев", "Подушки безопасности", "Электропривод", "Память настроек",
    "Электростеклоподъемники", "Электростеклоподъёмники", "Шины и диски",
    "Усилитель руля", "Фары", "Салон",
}


class OmkarInput(BaseModel):
    """Запрашивает только полные карточки по проверенным ссылкам без мониторинга."""

    startUrls: list[str] = Field(min_length=1, max_length=15)
    maxResults: Literal[1] = 1
    fullDetails: Literal[True] = True
    monitoring: Literal["off"] = "off"


class IncompleteCard(ListingExcluded):
    """Позволяет дочитать данные по ссылке, если нет явного основания для отсева."""


class OmkarAd(BaseModel):
    """Описывает данные, необходимые для подтверждения цены и идентичности машины."""

    listing_id: str = Field(coerce_numbers_to_str=True, pattern=r"^[0-9]{6,12}$")
    avito_url: str
    title: str
    category: Literal["Автомобили"]
    is_active: bool
    is_closed: bool
    is_reserved: bool = False
    has_full_details: bool
    scraped_at: AwareDatetime
    price: Decimal = Field(gt=0, allow_inf_nan=False)
    price_currency: Literal["RUB"]
    price_text: str
    car_year: int
    car_mileage_km: int | None = Field(default=None, ge=0)
    vehicle_type: str | None = None
    condition: str | None = None
    description: str | None = None
    city: str | None = None
    address: str | None = None
    seller_type: str | None = None
    seller_is_company: bool | None = None
    seller_name: str | None = None
    listed_at: str | None = None
    specs: str | None = None
    equipment: str | None = None
    image_urls: str | None = None
    badges: str | None = None
    labels: str | None = None


def _groups(raw: str | None) -> dict[str, str]:
    """Разделяет группы параметров по первому двоеточию и скрывает контакты."""
    groups = {}
    for pair in (raw or "").split("|"):
        key, _, value = pair.partition(":")
        if key.strip() and value.strip():
            groups[key.strip()] = mask_contacts(" ".join(value.split()))
    return groups


def _options(groups: dict[str, str], description: str) -> list[str]:
    """Сохраняет смысл зависимых опций и исключает историю обслуживания."""
    options = []
    for key, values in groups.items():
        if key in {"Данные о ТО", "Цвет салона"}:
            continue
        for item in values.split(", "):
            if key in _CONTEXT:
                item = f"{key} {item[:1].lower()}{item[1:]}"
            if item and len(item) <= 160:
                options.append(item)
    return list(dict.fromkeys([*options, *avito_description_equipment(description)]))


def avito_stock(description: str | None, labels: str) -> bool | None:
    """Отличает наличие машины от рекламы доставки других машин в конце описания."""
    text = (description or "").casefold().translate(_LETTERS).replace("\xa0", " ")
    negative = (
        r"\b(?:нет в наличии|не в наличии|в наличии (?:нет|отсутствует)|в пути|"
        r"(?:под|на) заказ|продан[ао]?)\b"
    )
    if re.search(negative, labels, re.I):
        return False
    if re.search(r"переуступк\w* лизинг", text):
        return False
    # В конце карточки иногда предлагается подбор других машин отдельным абзацем.
    body = re.split(r"не нашли подходящ\w+ (?:авто|машин)", text, maxsplit=1)[0]
    body = re.sub(
        r"(?:привез[её]м|подбер[её]м)\s+друг\w+ [^\n.!?]*?под заказ", "", body,
    )
    if re.search(negative, body) or "предлагаем привезти" in body:
        return False
    if re.search(r"\bв наличии\b", labels, re.I) or re.search(
        r"(?:^[^\w\n]*|авто(?:мобиль|мобиля)?\s+|машина\s+|^.{0,100}202[0-9].{0,30})"
        r"(?:уже\s+)?в наличии\b|готов[ао]? к выдаче\b",
        body,
        re.M,
    ):
        return True
    return None


def _check(ad: OmkarAd, car: CarListing, attributes: dict[str, str]) -> None:
    """Отбрасывает неподтверждённые цены, закрытые объявления и подмену карточки."""
    if validate_listing_url(ad.avito_url).rsplit("_", 1)[-1] != car.external_id:
        raise InvalidListing("Подменён идентификатор Авито")
    if not ad.is_active or ad.is_closed or ad.is_reserved:
        raise ListingExcluded("Объявление закрыто или автомобиль забронирован.")
    now = datetime.now(UTC)
    if not now - timedelta(minutes=10) <= ad.scraped_at <= now + timedelta(minutes=1):
        raise InvalidListing("Проверка цены Авито устарела")
    displayed = " ".join(ad.price_text.split())
    match = re.fullmatch(r"(\d[\d ]*)\s*(?:₽|руб\.?|RUB)", displayed, re.I)
    if not match or Decimal(match[1].replace(" ", "")) != ad.price:
        raise ListingExcluded("Не подтверждена полная цена Авито без условий.")
    if car.year and ad.car_year != car.year:
        raise ListingExcluded("Год автомобиля изменился.")
    if attributes.get("Год выпуска", str(ad.car_year)) != str(ad.car_year):
        raise ListingExcluded("Год в характеристиках противоречит карточке.")
    for state in (ad.condition, attributes.get("Состояние")):
        if state and re.match(r"бит\w*|аварийн\w*|требует ремонта", state, re.I):
            raise ListingExcluded("Автомобиль повреждён.")


def _detail(ad: OmkarAd, car: CarListing, require_stock: bool) -> CarListing:
    """Строит полную карточку из нового ответа, сохраняя дату публикации из поиска."""
    attrs = _groups(ad.specs)
    _check(ad, car, attrs)
    labels = " ".join((ad.badges or "", ad.labels or "", attrs.get("Наличие", "")))
    stock = avito_stock(ad.description, labels)
    if stock is False:
        raise ListingExcluded("Автомобиль недоступен из наличия.")
    if require_stock and stock is None:
        raise IncompleteCard("Наличие автомобиля на Авито не подтверждено.")
    if not ad.has_full_details or not attrs or not ad.address or not ad.address.strip():
        raise IncompleteCard("Нет полной карточки с адресом Авито.")
    if "Тип кузова" in attrs:
        attrs["Кузов"] = attrs["Тип кузова"]
    groups = _groups(ad.equipment)
    if "Цвет салона" in groups:
        attrs["Цвет салона"] = groups["Цвет салона"]
    for badge in (ad.badges or "").split(", "):
        if badge.casefold() in {"продажа с ндс", "без ндс"}:
            attrs[badge] = "Да"
    facts = extract_vehicle_facts("\n".join(f"{key} {value}" for key, value in attrs.items()))
    facts.pop("mileage_km", None)
    if ad.car_mileage_km is not None:
        facts["mileage_km"] = ad.car_mileage_km
    facts["year"] = ad.car_year
    extra = dict(car.extra)
    extra[AVITO_ADDRESS_FIELD] = ad.address
    if ad.seller_is_company:
        record_seller_type(extra, label="Компания")
        if ad.seller_name:
            extra[SELLER_NAME_FIELD] = mask_contacts(ad.seller_name)
    record_seller_type(extra, label=ad.seller_type or "")
    extra["attributes"] = dict(attrs)
    extra["equipment_display"] = attrs.get("Комплектация")
    extra["engine_volume_display"] = attrs.get("Объём двигателя") or attrs.get("Объем двигателя")
    extra[LISTING_IN_STOCK_FIELD] = stock
    if ad.vehicle_type in {"Новые", "Новый"}:
        extra["vehicle_condition"] = "new"
    elif ad.vehicle_type == "С пробегом":
        extra["vehicle_condition"] = "used"
    brand, model = search_identity(ad.title)
    description = mask_contacts(ad.description or "")
    photos = [
        url for raw in (ad.image_urls or "").split(",")
        if (url := avito_image_url(raw.strip()))
    ]
    detail = CarListing.model_validate(
        {
            **facts,
            "source": "avito",
            "source_url": validate_listing_url(ad.avito_url),
            "external_id": ad.listing_id,
            "brand": brand,
            "model": model,
            "title": ad.title,
            "price": ad.price,
            "currency": "RUB",
            "country": car.country,
            "city": parse_city(ad.address) or ad.city,
            "color": attrs.get("Цвет"),
            "published_at": parse_publication_date(ad.listed_at) or car.published_at,
            "fetched_at": ad.scraped_at,
            "description_original": description,
            "equipment": _options(groups, description),
            "photos": list(dict.fromkeys(photos)),
            "extra": extra,
        },
    )
    return detail.model_copy(update={"model": avito_listing_model(detail)})


def parse_details(
    content: bytes,
    ads: dict[str, CarListing],
    require_stock: bool,
) -> dict[str, CarListing | ListingExcluded]:
    """Сопоставляет только запрошенные ID, изолирует пропуски и повреждённые строки."""
    try:
        rows = _ROWS.validate_json(content)
    except ValidationError as exc:
        raise ProviderRequestRejected("Неверный формат ответа Omkar") from exc
    results: dict[str, CarListing | ListingExcluded] = {}
    for row in rows:
        try:
            ad = OmkarAd.model_validate(row)
            car = ads.get(ad.listing_id)
            if car is None:
                continue
            if ad.listing_id in results:
                results[ad.listing_id] = ListingExcluded("Дублирующаяся карточка Авито.")
                continue
            try:
                results[ad.listing_id] = _detail(ad, car, require_stock)
            except ListingExcluded as exc:
                results[ad.listing_id] = exc
        except (InvalidListing, ValidationError) as exc:
            if isinstance(row, dict) and (key := str(row.get("listing_id"))) in ads:
                results[key] = ListingExcluded("Некорректная карточка Авито.")
            log.warning("Omkar Avito rejected row error=%s", type(exc).__name__)
    return results
