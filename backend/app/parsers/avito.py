"""Normalize visible Avito vehicle facts, without reading private application state."""

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from app.domain.errors import InvalidListing
from app.domain.publication import publication_date_iso
from app.domain.schemas import CarListing
from app.domain.urls import validate_public_url
from app.parsers.base import mask_contacts
from app.parsers.location import parse_city
from app.parsers.normalization import normalize_listing
from app.providers.base import ProviderAccessRestricted, ProviderUnavailable

LISTING_PATH = re.compile(r"/[a-z0-9_-]+/avtomobili/[a-z0-9_.-]+_(\d{8,20})/?")
CHALLENGE = re.compile(
    r"доступ ограничен|проверка безопасности|подтвердите,? что вы|проверяем браузер|"
    r"страница не загрузилась из-за\s+проблем с IP|captcha|"
    r"слишком много запросов|временно заблокирован",
    re.I,
)
REMOVED = re.compile(r"объявление (?:снято|удалено|закрыто)|объявление не найдено", re.I)


@dataclass(frozen=True)
class AvitoDocument:
    url: str
    title: str
    text: str
    photos: tuple[str, ...] = ()
    fetched_at: datetime = field(default_factory=lambda: datetime.now(UTC))


def validate_listing_url(url: str) -> str:
    url = validate_public_url(url, {"avito.ru", "www.avito.ru"})
    parts = urlsplit(url)
    if not LISTING_PATH.fullmatch(parts.path) or any(
        key not in {"context", "from", "share", "utm_source", "utm_medium", "utm_campaign"}
        for key, _ in parse_qsl(parts.query, keep_blank_values=True)
    ):
        raise InvalidListing("Нужна прямая HTTPS-ссылка на автомобиль Авито")
    return urlunsplit(("https", "www.avito.ru", parts.path.rstrip("/"), "", ""))


def ensure_available(text: str) -> None:
    if CHALLENGE.search(text[:8000]):
        raise ProviderAccessRestricted("Авито ограничил доступ или запросил проверку безопасности")
    if REMOVED.search(text[:2000]):
        raise ProviderUnavailable("Объявление Авито снято с публикации или недоступно")


def vehicle_identity(title: str) -> tuple[str, str]:
    name = re.split(r",\s*\d{4}\b|\s+\d+(?:[.,]\d+)?\s+(?:AT|MT|CVT|AMT)\b", title)[0]
    name = name.strip()
    for brand in ("Land Rover", "Great Wall", "Alfa Romeo", "Aston Martin"):
        if name.casefold().startswith(brand.casefold() + " "):
            return brand, name[len(brand) + 1 :]
    parts = name.split(maxsplit=1)
    if len(parts) != 2:
        raise InvalidListing("Авито: не удалось прочитать марку и модель")
    return parts[0], parts[1]


def asking_price(text: str) -> str:
    text = re.split(r"\n(?:Расположение|Описание|Дополнительные опции)\n", text, maxsplit=1)[0]
    unconditional = re.search(r"Цена без скидки\s*\n\s*(\d[\d ]*)\s*₽", text)
    if unconditional:
        return unconditional[1].replace(" ", "")
    header = text.split("Характеристики", 1)[0]
    match = re.search(r"(?m)^\s*(\d[\d ]*)\s*₽\s*$", header)
    if match is None:
        raise InvalidListing("Авито: не найдена безусловная цена автомобиля")
    return match[1].replace(" ", "")


def photo_urls(values: tuple[str, ...]) -> list[str]:
    result = []
    for value in values[:50]:
        try:
            url = validate_public_url(value)
            host = urlsplit(url).hostname or ""
            if host.endswith(".avito.st") and url not in result:
                result.append(url)
        except ValueError:
            continue
    return result


def parse_avito_listing(document: AvitoDocument) -> CarListing:
    ensure_available(document.title + "\n" + document.text)
    url = validate_listing_url(document.url)
    title = " ".join(document.title.split())
    text = "\n".join(" ".join(line.split()) for line in document.text.splitlines())
    location = re.search(
        r"(?ms)^Расположение\n(.+?)(?=^Показать карту$|\Z)",
        text.split("\nОписание\n", 1)[0],
    )
    if len(text) > 100_000 or "Характеристики" not in text:
        raise InvalidListing("Авито: не найдены характеристики и цена автомобиля")
    brand, model = vehicle_identity(title)
    block = text.split("Характеристики", 1)[1].split("Все характеристики", 1)[0]
    attributes = {
        key.strip(): mask_contacts(value.strip())
        for key, value in re.findall(r"(?m)^([^:\n]{1,60}):\s*([^\n]+)$", block)
        if key.strip() not in {"VIN или номер кузова", "VIN", "Госномер"}
    }
    year = attributes.get("Год выпуска")
    title_year = re.search(r",\s*((?:19|20)\d{2})(?:,|$)", title)
    mileage = attributes.get("Пробег")
    title_mileage = re.search(r",\s*(\d[\d ]*)\s*км\b", title)
    power = re.search(r"(\d+(?:[.,]\d+)?)\s*л\.\s*с\.", attributes.get("Модификация", ""))
    description = ""
    if "\nОписание\n" in text:
        description = text.split("\nОписание\n", 1)[1]
        description = re.split(
            r"\n(?:Дополнительные опции|Кредит на автомобиль|№\s*\d+)", description
        )[0]
    match = LISTING_PATH.fullmatch(urlsplit(url).path)
    assert match is not None
    publication_labels = re.findall(
        r"(?m)^№\s*" + re.escape(match[1]) + r"\s*[·•]\s*([^\n]+)$", text
    )
    car = normalize_listing(
        {
            "external_id": match[1],
            "source_url": url,
            "title": title,
            "brand": brand,
            "model": model,
            "year": int(year) if year else int(title_year[1]) if title_year else None,
            "mileage_km": mileage or (title_mileage[1] + " км" if title_mileage else None),
            "price": asking_price(text),
            "currency": "RUB",
            "country": "RU",
            "city": parse_city(location[1].replace("\n", ", ")) if location else None,
            "published_at": publication_date_iso(
                publication_labels[-1] if publication_labels else None, now=document.fetched_at
            ),
            "fuel_type": attributes.get("Тип двигателя"),
            "transmission": attributes.get("Коробка передач"),
            "color": attributes.get("Цвет"),
            "power_hp": power[1].replace(",", ".") if power else None,
            "description_original": mask_contacts(description.strip()),
            "photos": photo_urls(document.photos),
            "extra": {
                "attributes": attributes,
                "engine_volume_display": attributes.get("Объём двигателя"),
                "equipment_display": attributes.get("Комплектация"),
                "country_assumption": "seller_market",
                "physical_location_verified": False,
            },
            "provenance": {
                "provider": "avito",
                "method": "public_browser",
                "verification": "seller_claims_unverified",
            },
        },
        source="avito",
    )
    car.originals = {
        "public_vehicle_attributes": {key: value for key, value in attributes.items()},
        "title": title,
    }
    return car
