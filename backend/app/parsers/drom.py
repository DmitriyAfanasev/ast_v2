"""Public Drom JSON-LD and visible vehicle facts; no private application state."""

import re
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Tag
from pydantic import JsonValue

from app.domain.city import parse_city
from app.domain.errors import ApplicationError, InvalidListing
from app.domain.listing_data import LISTING_IN_STOCK_FIELD
from app.domain.listing_urls import drom_url as validate_listing_url
from app.domain.publication import publication_date_iso
from app.domain.schemas import CarListing
from app.domain.seller_exclusions import SELLER_NAME_FIELD
from app.domain.urls import validate_public_url
from app.parsers.base import (
    JsonLdParser,
    extract_seller_equipment,
    extract_vehicle_facts,
    mask_contacts,
    walk_json_objects,
)
from app.parsers.normalization import normalize_listing
from app.parsers.seller import organization_from_offer, record_seller_type, visible_seller_name


def _text(element: Tag | None) -> str:
    """Возвращает нормализованный текст элемента.

    :param element: Элемент страницы.
    :returns: Извлечённый текст.
    """
    return " ".join(element.get_text(" ", strip=True).split()) if element else ""


def _photos(images: Any) -> list[str]:
    """Извлекает уникальные ссылки на фотографии в исходном порядке.

    :param images: Снимки в порядке обработки.
    :returns: Ссылки на фотографии.
    """
    result: list[str] = []
    for image in images if isinstance(images, list) else [images]:
        url = image.get("contentUrl", image.get("url")) if isinstance(image, dict) else image
        if not isinstance(url, str):
            continue
        try:
            url = validate_public_url(url)
        except ValueError:
            continue
        host = urlsplit(url).hostname or ""
        if host != "s.auto.drom.ru" and not re.fullmatch(r"s\d+\.(?:auto\.)?drom\.ru", host):
            continue
        if url not in result:
            result.append(url)
    return result[:30]


def _vehicle_record(node: dict[str, Any]) -> dict[str, Any]:
    """Преобразует JSON-LD автомобиля в поля карточки.

    :param node: Узел разметки.
    :returns: Поля запроса к модели.
    :raises InvalidListing: Карточка не соответствует требованиям к объявлению.
    """
    offer = node.get("offers", node)
    if not isinstance(offer, dict):
        raise InvalidListing("Drom: некорректная цена объявления")
    url = validate_listing_url(offer.get("url", node.get("url", "")))
    path = urlsplit(url).path.strip("/").split("/")
    brand = node.get("brand")
    if isinstance(brand, dict):
        brand = brand.get("name")
    mileage = node.get("mileageFromOdometer")
    mileage_value = None
    if isinstance(mileage, dict) and mileage.get("value") is not None:
        unit = mileage.get("unitCode")
        if unit not in {"KMT", "SMI"}:
            raise InvalidListing("Drom: неизвестная единица пробега")
        mileage_value = str(mileage["value"]) + (" miles" if unit == "SMI" else " km")
    return {
        "external_id": path[-1].removesuffix(".html"),
        "source_url": url,
        "brand": brand or path[-3].replace("_", " "),
        "model": node.get("model") or path[-2].replace("_", " "),
        "title": node.get("name", ""),
        "price": offer["price"],
        "currency": offer.get("priceCurrency"),
        "country": "RU",
        "year": node.get("vehicleModelDate", node.get("productionDate")),
        "mileage_km": mileage_value,
        "color": node.get("color"),
        "published_at": publication_date_iso(node.get("datePublished") or node.get("datePosted")),
        "source_updated_at": publication_date_iso(node.get("dateModified")),
        "photos": _photos(node.get("image", [])),
        "provenance": {
            "provider": "drom",
            "method": "public_html",
            "verification": "seller_claims_unverified",
        },
        "extra": {"country_assumption": "seller_market", "physical_location_verified": False},
    }


def _add_visible_facts(record: dict[str, Any], text: str) -> None:
    """Дополняет карточку видимыми характеристиками.

    :param record: Запись для обработки.
    :param text: Обрабатываемый текст.
    """
    record.update(extract_vehicle_facts(text))
    for token, canonical in (("акпп", "automatic"), ("мкпп", "manual")):
        if re.search(r"\b" + token + r"\b", text, re.I):
            record["transmission"] = canonical
    liters = re.search(r"(\d+(?:[.,]\d+)?)\s*л(?=$|[\s,;)])", text)
    if liters:
        record["extra"]["engine_volume_display"] = liters[1].replace(".", ",") + " л"
    exact_cc = re.search(r"(\d[\d ]*)\s*см[³3]", text)
    if exact_cc:
        record["engine_volume_cm3"] = int(exact_cc[1].replace(" ", ""))


def _specifications(soup: BeautifulSoup) -> dict[str, str]:
    """Собирает таблицу характеристик объявления.

    :param soup: Дерево разобранной HTML-страницы.
    :returns: Значения полей по именам.
    """

    def table_facts(table: Tag) -> dict[str, str]:
        """Читает пары характеристики и значения из таблицы.

        :param table: Таблица характеристик.
        :returns: Значения полей по именам.
        """
        facts = {}
        for row in table.select("tr"):
            cells = row.find_all(["th", "td"], recursive=False)
            if len(cells) < 2:
                continue
            key = _text(row.select_one('[data-ftid="property"]') or cells[0]).rstrip(":")
            value = _text(row.select_one('[data-ftid="value"]') or cells[1])
            if key and value:
                facts[key] = value
        return facts

    table = soup.select_one('[data-ftid="bulletin-specifications"]')
    if table is not None:
        facts = table_facts(table)
        if facts:
            return facts
    for table in soup.select("table"):
        facts = table_facts(table)
        if {"Двигатель", "Коробка передач", "Пробег"}.issubset(facts):
            return facts
    return {}


def _seller_nodes(soup: Tag, selector: str) -> list[Tag]:
    """Исключает из данных продавца описание и рекомендации других объявлений.

    :param soup: Дерево разобранной HTML-страницы.
    :param selector: Селектор элемента страницы.
    :returns: Элементы с данными продавца.
    """
    return [
        node for node in soup.select(selector)
        if not node.find_parent(attrs={"data-ftid": ["bulletin-description", "bulls-list_bull"]})
    ]


def _detail_seller(soup: Tag) -> str | None:
    """Читает название из ссылки, которая ведёт в ту же карточку продавца.

    :param soup: Дерево разобранной HTML-страницы.
    :returns: Имя продавца, если есть, иначе None.
    """
    label = "смотреть карточку продавца"
    links = _seller_nodes(soup, "a[href]")
    profile = next((link.get("href") for link in links if _text(link).casefold() == label), None)
    if profile is not None:
        for link in links:
            if link.get("href") == profile and _text(link).casefold() != label:
                if name := visible_seller_name(link):
                    return name
    names = _seller_nodes(soup, '[data-ftid="bulletin-seller-name"]')
    return visible_seller_name(names[0]) if names else None


def _read_detail_seller(extra: dict[str, JsonValue], soup: BeautifulSoup) -> None:
    """Сверяет дилерскую карточку с типом продавца и сохраняет название организации.

    :param extra: Дополнительные данные площадки.
    :param soup: Дерево разобранной HTML-страницы.
    """
    for badge in _seller_nodes(soup, '[data-ftid="bulletin-seller-type"]'):
        record_seller_type(extra, label=_text(badge))
    dealers = _seller_nodes(soup, '[data-ftid="bulletin-card_dealer"]')
    if dealers:
        record_seller_type(extra, label="Дилер")
        title = dealers[0].select_one('[data-ftid="bulletin-card_title"]')
        seller = visible_seller_name(title) or _detail_seller(dealers[0])
    else:
        seller = _detail_seller(soup)
    if seller:
        extra[SELLER_NAME_FIELD] = seller


class DromListingClosed(ApplicationError):
    """Дром закрыл объявление, но продажа автомобиля подтверждена не всегда.

    :ivar sold: Признак продажи.
    """

    def __init__(self, *, sold: bool) -> None:
        """Сохраняет признак явного подтверждения продажи площадкой.

        :param sold: Признак продажи.
        """
        self.sold = sold
        super().__init__("Автомобиль уже продан" if sold else "Автомобиль снят с продажи")


def _sale_notice(soup: BeautifulSoup) -> Tag | None:
    """Находит отметку Дрома вне описания продавца и карточек других машин.

    :param soup: Дерево разобранной HTML-страницы.
    :returns: Элемент с отметкой о продаже, если есть, иначе None.
    """
    for title in soup.select(
        '[data-ftid="prevent_sold-title"], [data-ftid="prevent_sold_archived-title"]',
    ):
        if not title.find_parent(attrs={"data-ftid": ["bulletin-description", "bulls-list_bull"]}):
            return title
    return None


def _add_detail(record: dict[str, Any], soup: BeautifulSoup, sale_notice: Tag | None) -> None:
    """Добавляет данные страницы объявления к карточке.

    :param record: Запись для обработки.
    :param soup: Дерево разобранной HTML-страницы.
    :param sale_notice: Отметка о продаже.
    """
    location_banner = soup.select_one('[data-ftid="bulletin-location-banner"]')
    if (
        sale_notice is not None
        or "услуга покупки и привоза авто" in _text(location_banner).casefold()
    ):
        record["extra"][LISTING_IN_STOCK_FIELD] = False
    _read_detail_seller(record["extra"], soup)
    city = parse_city(_text(soup.select_one('[data-ftid="city"] [data-ftid="value"]')))
    if city:
        record["city"] = city
    publication_label = re.compile(
        r"^Объявление\s+" + re.escape(record["external_id"]) + r"\s+от\s+(.+)$"
    )
    for label in soup.find_all(string=publication_label):
        if label.find_parent(attrs={"data-ftid": "bulletin-description"}) is not None:
            continue
        match = publication_label.fullmatch(str(label).strip())
        published = publication_date_iso(match[1]) if match else None
        if published is not None and match is not None:
            record["published_at"] = published
            record["extra"]["publication_date_display"] = match[1]
            break
    attributes = _specifications(soup)
    _add_visible_facts(record, " ".join(f"{k} {v}" for k, v in attributes.items()))
    if attributes.get("Пробег", "").strip().casefold() == "новый автомобиль":
        record["extra"]["vehicle_condition"] = "new"
    if attributes.get("Цвет"):
        record["color"] = attributes["Цвет"]
    if attributes.get("Комплектация"):
        record["extra"]["equipment_display"] = attributes["Комплектация"]
    record["extra"]["attributes"] = attributes
    description = soup.select_one('[data-ftid="bulletin-description"] [data-ftid="value"]')
    if description is None or not _text(description):
        # Drom has changed the inner description markup over time. Keep the
        # whole visible description block when the dedicated value node is absent.
        description = soup.select_one('[data-ftid="bulletin-description"]')
    text = description.get_text("\n", strip=True) if description else ""
    record["description_original"] = mask_contacts(text)
    record["equipment"] = extract_seller_equipment(text.splitlines())
    gallery = _photos(
        [
            a.get("href")
            for a in soup.select('[data-ftid="bull-page_bull-gallery_thumbnails"] a[href]')
        ]
    )
    if gallery:
        record["photos"] = gallery


def _summary_cards(soup: BeautifulSoup) -> dict[str, Tag]:
    """Индексирует видимые объявления с корректными ссылками.

    :param soup: Дерево разобранной HTML-страницы.
    :returns: Карточки выдачи по идентификаторам.
    """
    cards = {}
    for card in soup.select('[data-ftid="bulls-list_bull"]'):
        link = card.select_one('a[data-ftid="bull_title"][href]')
        if link is not None:
            try:
                cards[validate_listing_url(str(link["href"]))] = card
            except ValueError:
                continue
    return cards


def _add_summary(record: dict[str, Any], summary_card: Tag) -> None:
    """Дополняет запись видимыми характеристиками из краткой выдачи.

    :param record: Запись для обработки.
    :param summary_card: Краткая карточка объявления.
    """
    if any(
        line.strip().casefold() == "новый"
        for line in summary_card.get_text("\n", strip=True).splitlines()
    ):
        record["extra"]["vehicle_condition"] = "new"
    subtitle = _text(summary_card.select_one('[data-ftid="bull_subtitle"]'))
    if subtitle:
        record["extra"]["equipment_display"] = subtitle
    record["city"] = parse_city(
        _text(summary_card.select_one('[data-ftid="bull_location"]'))
    )
    record["source_updated_at"] = (
        publication_date_iso(_text(summary_card.select_one('[data-ftid="bull_date"]')))
        or record["source_updated_at"]
    )
    _add_visible_facts(
        record,
        _text(
            summary_card.select_one('[data-ftid="component_inline-bull-description"]')
        ),
    )


def parse_drom_html(
    html: str,
    *,
    page_url: str | None = None,
    require_active: bool = False,
) -> list[CarListing]:
    """Разбирает Дром и при требовании актуальности отклоняет закрытую карточку.

    :param html: Исходная разметка страницы.
    :param page_url: Адрес страницы для разрешения ссылок.
    :param require_active: Требовать ли активное объявление.
    :returns: Карточки объявлений в порядке выдачи.
    :raises DromListingClosed: Объявление снято с публикации.
    :raises InvalidListing: В HTML Drom не найдена поддерживаемая разметка объявлений.
    """
    parser = JsonLdParser()
    parser.feed(html)
    nodes = [node for doc in parser.documents for node in walk_json_objects(doc)]
    # Car records carry facts absent from duplicate nested/search Offers.
    cars = [n for n in nodes if n.get("@type") in ("Car", "Vehicle")]
    offers = [n for n in nodes if n.get("@type") == "Offer"]
    soup = BeautifulSoup(html, "html.parser")
    for hidden in soup.select('script, style, [hidden], [aria-hidden="true"]'):
        hidden.decompose()
    primary_url = validate_listing_url(page_url) if page_url else None
    sale_notice = _sale_notice(soup) if primary_url else None
    if require_active and sale_notice is not None:
        sold = re.fullmatch(
            r"(?:(?:этот )?автомобиль )?(?:уже )?продан[.!]?",
            _text(sale_notice),
            re.IGNORECASE,
        )
        raise DromListingClosed(sold=sold is not None)
    cards = _summary_cards(soup)
    listings: dict[str, CarListing] = {}
    for node in cars + offers:
        try:
            record = _vehicle_record(node)
            offer = node.get("offers", node)
            raw_seller = offer.get("seller") if isinstance(offer, dict) else None
            seller = organization_from_offer(raw_seller)
            existing = listings.get(record["external_id"])
            if existing is not None:
                record_seller_type(existing.extra, raw_seller)
                if seller:
                    existing.extra.setdefault(SELLER_NAME_FIELD, seller)
                continue
            record_seller_type(record["extra"], raw_seller)
            if seller:
                record["extra"][SELLER_NAME_FIELD] = seller
            summary_card = cards.get(record["source_url"])
            if summary_card is not None:
                _add_summary(record, summary_card)
            if record["source_url"] == primary_url:
                _add_detail(record, soup, sale_notice)
            listings[record["external_id"]] = normalize_listing(record, source="drom")
        except (ValueError, TypeError, KeyError):
            continue
    if listings:
        return list(listings.values())
    if (
        not cars
        and not offers
        and any(n.get("@type") == "AggregateOffer" and n.get("offers") == [] for n in nodes)
    ):
        return []
    raise InvalidListing("В HTML Drom не найдена поддерживаемая разметка объявлений")
