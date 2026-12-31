"""Public Auto.ru vehicle facts; missing facts remain unknown seller claims."""

import re
from decimal import Decimal
from html.parser import HTMLParser
from typing import Any, cast
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from pydantic import JsonValue

from app.domain.city import parse_city
from app.domain.errors import InvalidListing
from app.domain.listing_urls import auto_ru_path as listing_path
from app.domain.listing_urls import auto_ru_url as validate_listing_url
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


def sanitize_vehicle_data(value: JsonValue) -> JsonValue:
    # Retain source vehicle values, omit seller identity/contact and free text
    # (which can contain phone numbers). No full-page/session state is retained.
    """Удаляет контакты и служебные поля из структурированных данных.

    :param value: Исходное значение для проверки.
    :returns: Данные в формате JSON.
    """
    if isinstance(value, dict):
        return {
            k: sanitize_vehicle_data(v)
            for k, v in value.items()
            if k
            not in {
                "seller",
                "creator",
                "author",
                "email",
                "telephone",
                "address",
                "contactPoint",
                "description",
            }
        }
    if isinstance(value, list):
        return [sanitize_vehicle_data(v) for v in value]
    return value


def extract_photo_urls(value: JsonValue) -> list[str]:
    """Извлекает уникальные ссылки на фотографии в исходном порядке.

    :param value: Исходное значение для проверки.
    :returns: Ссылки на снимки.
    """
    result: dict[str | tuple[str, str], tuple[int, str]] = {}
    for item in value if isinstance(value, list) else [value]:
        url = item.get("contentUrl") if isinstance(item, dict) else item
        if not isinstance(url, str):
            continue
        try:
            url = validate_public_url(
                url, {"avatars.avto.ru", "avatars.mds.yandex.net", "photo.auto.ru"}
            )
        except ValueError:
            continue
        parts = urlsplit(url)
        size = re.fullmatch(r"(\d+)x(\d+)", parts.path.rsplit("/", 1)[-1])
        key = (parts.netloc, parts.path.rsplit("/", 1)[0]) if size else url
        score = int(size[1]) * int(size[2]) if size else 0
        if key not in result or score > result[key][0]:
            result[key] = (score, url)
    return [url for _, url in result.values()]


def parse_jsonld_listings(html: str) -> list[CarListing]:
    """Разбирает JSON-LD и возвращает найденные карточки.

    :param html: Исходная разметка страницы.
    :returns: Карточки объявлений в порядке выдачи.
    :raises InvalidListing: В HTML Auto.ru не найдена поддерживаемая JSON-LD разметка объявлений.
    """
    parser = JsonLdParser()
    parser.feed(html)
    listings: dict[str, CarListing] = {}
    recognized = False
    for doc in parser.documents:
        for node in walk_json_objects(doc):
            if node.get("@type") == "AggregateOffer" and isinstance(node.get("offers"), list):
                recognized = True
            if node.get("@type") not in {"Product", "Car", "Vehicle", "Offer"}:
                continue
            offer = node.get("offers", node)
            if not isinstance(offer, dict) or "price" not in offer:
                continue
            try:
                url = validate_listing_url(offer.get("url", node.get("url", "")))
                match = listing_path(urlsplit(url).path)
                if match is None:
                    continue
                brand, model, external_id = match.groups()
                images = node.get("image", offer.get("image", []))
                title = node.get("name") or (
                    images.get("name") if isinstance(images, dict) else None
                )
                record = {
                    "external_id": external_id,
                    "url": url,
                    "make": node.get("brand", brand)
                    if isinstance(node.get("brand", brand), str)
                    else brand,
                    "model": model,
                    "title": title or f"{brand} {model}",
                    "price": offer["price"],
                    "currency": offer.get("priceCurrency"),
                    "country": "RU",
                    "year": node.get("productionDate"),
                    "color": node.get("color"),
                    "photos": extract_photo_urls(images),
                    "freshness": "unknown",
                    "published_at": publication_date_iso(
                        node.get("datePublished")
                        or node.get("datePosted")
                        or offer.get("datePublished")
                        or offer.get("datePosted")
                    ),
                    "source_updated_at": publication_date_iso(
                        node.get("dateModified") or offer.get("dateModified")
                    ),
                    "provenance": {
                        "provider": "auto_ru",
                        "method": "public_html",
                        "verification": "seller_claims_unverified",
                    },
                }
                listing = normalize_listing(record, source="auto_ru")
                if seller := organization_from_offer(offer.get("seller")):
                    listing.extra[SELLER_NAME_FIELD] = seller
                listing.originals = {
                    key: sanitize_vehicle_data(value) for key, value in node.items()
                }
                # Product carries more facts than its nested Offer.
                existing = listings.setdefault(external_id, listing)
                record_seller_type(existing.extra, offer.get("seller"))
                if seller:
                    existing.extra.setdefault(SELLER_NAME_FIELD, seller)
                recognized = True
            except (ValueError, TypeError, KeyError):
                continue
    if not recognized:
        raise InvalidListing("В HTML Auto.ru не найдена поддерживаемая JSON-LD разметка объявлений")
    return list(listings.values())


class VehicleFactsParser(HTMLParser):
    """Читает только явные DOM-контейнеры автомобиля, не весь текст страницы и state.

    :ivar stack: Стек открытых элементов.
    :ivar cards: Карточки результатов поиска.
    :ivar rows: Строки выборки.
    :ivar attributes: Характеристики объявления.
    :ivar description: Описание объявления.
    :ivar equipment: Опции оснащения автомобиля.
    :ivar heading: Заголовок раздела.
    """

    def __init__(self) -> None:
        """Начинает разбор с пустым состоянием."""
        super().__init__()
        self.stack: list[dict[str, Any]] = []
        self.cards: dict[str, tuple[str, dict[str, str]]] = {}
        self.rows: list[str] = []
        self.attributes: dict[str, str] = {}
        self.description: list[str] = []
        self.equipment: list[str] = []
        self.heading: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Обновляет состояние при открытии тега.

        :param tag: Элемент HTML.
        :param attrs: Атрибуты карточки.
        """
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        prefixes = (
            "ListingItemUniversalSpecs-",
            "CardInfoSummarySimpleRow-",
            "CardInfoSummaryComplexRow-",
            "CardDescriptionHTML-",
            "CardInfoSummarySimpleRow__label-",
            "CardInfoSummarySimpleRow__content-",
            "CardInfoSummaryComplexRow__cellTitle-",
            "CardInfoSummaryComplexRow__cellValue-",
            "ListingItemUniversalSpecs__complectationValue-",
            "ListingItemUniversalSpecs__subtitle-",
            "CardComplectation__option-",
            "CardComplectation-",
            "CardOfferHead__title-",
            "CardHead__title",
        )
        kind = next((p for p in prefixes if any(c.startswith(p) for c in classes)), None)
        if tag == "li" and any(frame["kind"] == "CardComplectation-" for frame in self.stack):
            kind = "CardComplectation__option-"
        if tag not in {"img", "br", "hr", "input", "meta", "link", "source", "wbr"}:
            self.stack.append(
                {
                    "tag": tag,
                    "kind": kind,
                    "text": [],
                    "url": None,
                    "fields": {},
                    "blocked": tag in {"script", "style"}
                    or attributes.get("aria-hidden") == "true"
                    or "hidden" in attributes
                    or any("Tooltip" in c for c in classes),
                }
            )
        if tag == "a" and "ListingItemTitle__link" in classes:
            for frame in reversed(self.stack):
                if frame["kind"] == "ListingItemUniversalSpecs-":
                    frame["url"] = attributes.get("href")
                    break

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Обрабатывает самозакрывающийся тег.

        :param tag: Элемент HTML.
        :param attrs: Атрибуты карточки.
        """
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, text: str) -> None:
        """Добавляет видимый текст к текущему полю.

        :param text: Обрабатываемый текст.
        """
        if any(frame["blocked"] for frame in self.stack):
            return
        for frame in self.stack:
            if frame["kind"]:
                frame["text"].append(text)

    def handle_endtag(self, tag: str) -> None:
        """Завершает текущее поле при закрытии тега.

        :param tag: Элемент HTML.
        """
        index = next(
            (i for i in range(len(self.stack) - 1, -1, -1) if self.stack[i]["tag"] == tag), None
        )
        if index is None:
            return
        frames = self.stack[index:]
        del self.stack[index:]
        for frame in reversed(frames):
            kind = frame["kind"] or ""
            text = " ".join(" ".join(frame["text"]).split())
            if not text:
                continue
            if any(x in kind for x in ("__label-", "__cellTitle-")):
                role = "label"
            elif any(x in kind for x in ("__content-", "__cellValue-")):
                role = "value"
            else:
                role = kind
            for parent in reversed(self.stack):
                if parent["kind"]:
                    parent["fields"][role] = text
            if frame["url"]:
                self.cards[frame["url"]] = (text, frame["fields"])
            elif kind in {"CardInfoSummarySimpleRow-", "CardInfoSummaryComplexRow-"}:
                self.rows.append(text)
                fields = frame["fields"]
                if fields.get("label") and fields.get("value"):
                    self.attributes[fields["label"]] = fields["value"]
            elif kind == "CardDescriptionHTML-":
                self.description.append(mask_contacts(text))
            elif kind == "CardComplectation__option-":
                self.equipment.append(text)
            elif kind in {"CardOfferHead__title-", "CardHead__title"}:
                self.heading.append(text)


def _visible_price(container: Any) -> int | None:
    """Извлекает видимую цену из карточки.

    :param container: Контейнер зависимостей процесса.
    :returns: Цена, видимая на странице, если есть, иначе None.
    """
    if container is None:
        return None
    # Conditional "от" prices require discounts; use the explicit undiscounted price.
    text = " ".join(container.get_text(" ", strip=True).split())
    full_price = re.search(r"(\d[\d\s]*)\s*₽\s*без скидок", text, re.IGNORECASE)
    if full_price:
        return int(re.sub(r"\s", "", full_price[1]))
    title = container.select_one('[class*="Price__title-"]') or container.select_one(
        ".OfferPriceCaption__price"
    )
    candidate = " ".join(title.get_text(" ", strip=True).split()) if title else text
    match = re.fullmatch(r"\s*(\d[\d\s]*)\s*₽\s*", candidate)
    return int(re.sub(r"\s", "", match[1])) if match else None


def _catalog_specs(soup: Any) -> dict[str, str]:
    """Собирает характеристики каталога со страницы.

    :param soup: Дерево разобранной HTML-страницы.
    :returns: Значения полей по именам.
    """
    result = {}
    for row in soup.select('[class*="ModificationInfo__option-"]'):
        name = row.select_one('[class*="ModificationInfo__optionName-"]')
        value = row.select_one('[class*="ModificationInfo__optionValue-"]')
        if name and value:
            key = " ".join(name.get_text(" ", strip=True).split())
            val = " ".join(value.get_text(" ", strip=True).split())
            if key and val:
                result[key[:150]] = val[:500]
    return result


def _seller_equipment(soup: Any) -> list[str]:
    """Берёт только явно выделенный продавцом список оснащения, не рекламный текст.

    :param soup: Дерево разобранной HTML-страницы.
    :returns: Оснащение продавца.
    """
    text = _seller_description(soup)
    if not text:
        return []
    result = extract_seller_equipment(text.splitlines())
    description = soup.select_one('[class*="CardDescriptionHTML-"]')
    if description:
        for section in description.select('ul[class*="CardDescriptionHTML__columns-"]'):
            heading = section.find_previous_sibling()
            if not heading or not re.fullmatch(
                r"(?:оснащение|комплектация|опции и оснащение)\s*:?",
                heading.get_text(" ", strip=True),
                re.IGNORECASE,
            ):
                continue
            for item in section.select('li[class*="CardDescriptionHTML__columnsItem-"]'):
                value = (
                    mask_contacts(" ".join(item.get_text(" ", strip=True).split()))
                    .rstrip(";.")
                    .strip()
                )
                if value and len(value) <= 200 and "скрыт]" not in value:
                    result.append(value)
    return list(dict.fromkeys(result))[:60]


def _seller_description(soup: Any) -> str:
    """Читает полное видимое описание продавца по известным вариантам разметки Auto.ru.

    :param soup: Дерево разобранной HTML-страницы.
    :returns: Описание от продавца.
    """
    description = (
        soup.select_one('[class*="CardDescriptionHTML-"]')
        or soup.select_one('[class*="CardDescription-"]')
        or soup.select_one('[data-testid*="description"]')
    )
    if not description:
        return ""
    lines = (" ".join(line.split()) for line in description.get_text("\n", strip=True).splitlines())
    return mask_contacts("\n".join(line for line in lines if line))


def _read_detail_seller(page: BeautifulSoup, listing: CarListing) -> None:
    """Дополняет основную карточку именем и метками продавца в обоих форматах Авто.ру.

    :param page: Страница для обработки.
    :param listing: Карточка объявления.
    """
    owner = page.select_one(".CardSellerNamePlace2__owner-info") or page
    name = owner.select_one(
        '.CardSellerNamePlace2__name, [class*="CardSellerNamePlace2__name-"], '
        '[class*="CardSellerNamePlace2"] a[href^="/diler/"]',
    )
    private = owner.select_one(".CardSellerNamePlace2__name_type_private")
    if not private and (seller := visible_seller_name(name)):
        listing.extra[SELLER_NAME_FIELD] = seller
    if owner.select_one(
        ".CardSellerNamePlace2__name_type_commercial, .CardSellerNamePlace2__address_salon",
    ):
        record_seller_type(listing.extra, label="Автосалон")
    if private:
        record_seller_type(listing.extra, label="Частное лицо")
    for badge in owner.select(
        '.CardSellerNamePlace2__type, .CardSellerNamePlace2__badge, '
        '[itemprop="seller"] [itemprop="additionalType"]',
    ):
        record_seller_type(listing.extra, label=visible_seller_name(badge) or "")


def _detail_photos(card: BeautifulSoup) -> list[str]:
    """Выбирает до тридцати фотографий из галереи основной карточки.

    :param card: Карточка объявления.
    :returns: Ссылки на снимки карточки.
    """
    photo_urls: list[JsonValue] = []
    for image in card.select(".ImageGalleryDesktop__image-container img"):
        candidates = [
            part.strip().split()[0]
            for part in str(image.get("srcset", "")).split(",")
            if part.strip()
        ]
        if not candidates and image.get("src"):
            candidates = [str(image["src"])]
        photo_urls.extend(
            "https:" + url if url.startswith("//") else url for url in candidates
        )
    return extract_photo_urls(photo_urls)[:30]


def _visible_attributes(car: CarListing, card: Any, detail: bool) -> None:
    """Дополняет автомобиль данными подробной страницы или строки выдачи.

    :param car: Карточка автомобиля.
    :param card: Карточка объявления.
    :param detail: Нужны ли подробные данные карточки.
    """
    if detail:
        _read_detail_seller(card, car)
        facts_parser = VehicleFactsParser()
        facts_parser.feed(str(card))
        attributes = facts_parser.attributes
        car.description_original = _seller_description(card) or "\n".join(
            facts_parser.description
        )
        car.equipment = _seller_equipment(card)
        city = card.select_one(".CardSellerNamePlace2__address .MetroListPlace__regionName")
        if city:
            car.city = parse_city(city.get_text(" ", strip=True))
        status = card.select_one(".CardHead__infoItem.CardHead__year")
        if status and status.get_text(" ", strip=True).casefold() == "новый":
            car.extra["vehicle_condition"] = "new"
        catalog_specs = _catalog_specs(card)
        if catalog_specs:
            car.extra["catalog_specs"] = cast(JsonValue, catalog_specs)
    else:
        attributes = {}
        subtitle = card.select_one('[class*="ListingItemUniversalSpecs__subtitle-"]')
        if subtitle and "•" in subtitle.get_text(" "):
            attributes["Цвет"] = subtitle.get_text(" ").rsplit("•", 1)[-1].strip()
        equipment = card.select_one(
            '[class*="ListingItemUniversalSpecs__complectationValue-"]'
        )
        if equipment:
            attributes["Комплектация"] = equipment.get_text(" ", strip=True)
    if attributes.get("Цвет"):
        car.color = attributes["Цвет"]
    if attributes.get("Комплектация"):
        car.extra["equipment_display"] = attributes["Комплектация"]
    car.extra["attributes"] = cast(JsonValue, attributes)
    if detail:
        car.photos = _detail_photos(card)


def _visible_listings(soup: BeautifulSoup, page_url: str | None) -> list[CarListing]:
    """Разбирает видимые карточки выдачи.

    :param soup: Дерево разобранной HTML-страницы.
    :param page_url: Адрес страницы для разрешения ссылок.
    :returns: Карточки объявлений в порядке выдачи.
    :raises InvalidListing: В HTML Auto.ru не найдены поддерживаемые карточки объявлений.
    """
    cards: list[Any] = list(soup.select('[class*="ListingItemUniversal-"]'))
    # A detail page has no listing wrapper; its address establishes the identity.
    if page_url:
        try:
            validate_listing_url(page_url)
        except ValueError:
            pass
        else:
            cards = [soup]
    result: dict[str, CarListing] = {}
    for card in cards:
        link = card.select_one("a.ListingItemTitle__link[href]")
        if card is soup:
            url = page_url or ""
            heading = card.select_one("h1.CardHead__title")
            title = heading.get_text(" ", strip=True) if heading else ""
            price_node = card.select_one('[class*="PriceUsedOfferNew-"]')
            specs = card
        else:
            url = str(link.get("href", "")) if link else ""
            title = link.get_text(" ", strip=True) if link else ""
            price_node = card.select_one('[class*="ListingItemUniversalPrice-"]')
            specs = card.select_one('[class*="ListingItemUniversalSpecs-"]') or card
        try:
            url = validate_listing_url(url)
            match = listing_path(urlsplit(url).path)
            price = _visible_price(price_node)
            if not match or not title or not price:
                continue
            brand, model, external_id = match.groups()
            if card is soup:
                rows = card.select(
                    '[class*="CardInfoSummarySimpleRow-"], [class*="CardInfoSummaryComplexRow-"]'
                )
                text = " ".join(row.get_text(" ", strip=True) for row in rows)
            else:
                text = specs.get_text(" ", strip=True)
            text = " ".join(text.split())
            facts = extract_vehicle_facts(text)
            year = re.search(r"\b((?:19|20)\d{2})\b", title)
            if not year and card is not soup:
                condition = card.select_one('[class*="ListingItemUniversalCondition-"]')
                year = re.search(
                    r"\b((?:19|20)\d{2})\b", condition.get_text(" ") if condition else ""
                )
            record: dict[str, Any] = {
                "external_id": external_id,
                "url": url,
                "make": brand,
                "model": model,
                "title": title,
                "price": price,
                "currency": "RUB",
                "country": "RU",
                "year": int(year[1]) if year else facts.get("year"),
                "provenance": {
                    "provider": "auto_ru",
                    "method": "visible_html",
                    "verification": "seller_claims_unverified",
                },
            }
            record.update({k: v for k, v in facts.items() if k != "year"})
            car = normalize_listing(record, source="auto_ru")
            liters = re.search(r"(\d+[.,]\d+)\s*л\b", text)
            if liters:
                car.extra["engine_volume_display"] = liters[1].replace(".", ",") + " л"
            _visible_attributes(car, card, card is soup)
            result[external_id] = car
        except (ValueError, TypeError, KeyError):
            continue
    if not result:
        raise InvalidListing("В HTML Auto.ru не найдены поддерживаемые карточки объявлений")
    return list(result.values())


class AutoRuListingSold(InvalidListing):
    """Авто.ру явно пометил автомобиль в карточке как проданный."""


def _check_sale_status(page: BeautifulSoup, page_url: str | None) -> None:
    """Проверяет только заголовок статуса самой карточки, исключая текст продавца.

    :param page: Страница для обработки.
    :param page_url: Адрес страницы для разрешения ссылок.
    :raises AutoRuListingSold: Автомобиль уже продан.
    """
    if not page_url or not listing_path(urlsplit(page_url).path):
        return
    title = page.select_one('[class*="CardSold__title"]')
    if title and re.search(
        r"\bавтомобиль\s+(?:уже\s+)?продан\b",
        title.get_text(" ", strip=True),
        re.IGNORECASE,
    ):
        raise AutoRuListingSold("Автомобиль уже продан")


def _primary_listing(listings: list[CarListing], page_url: str | None) -> CarListing | None:
    """Определяет, к какому объявлению относятся данные детальной страницы.

    :param listings: Карточки объявлений для обработки.
    :param page_url: Адрес страницы для разрешения ссылок.
    :returns: Карточка объявления, если есть, иначе None.
    """
    primary = next(
        (item for item in listings if page_url and item.source_url == page_url),
        None,
    )
    if primary is None and not page_url:
        primary = next(
            (
                item
                for item in listings
                if item.originals.get("@type") in ("Product", "Car", "Vehicle")
            ),
            None,
        )
    return primary


def _listing_cities(locations: BeautifulSoup) -> dict[str, str | None]:
    """Сопоставляет города из выдачи с нормализованными адресами объявлений.

    :param locations: Допустимые места поиска.
    :returns: Города по объявлениям, если известны.
    """
    cities = {}
    for location_card in locations.select(
        '.ListingItem, [class^="ListingItem-"], [class*=" ListingItem-"]'
    ):
        link = location_card.select_one("a.ListingItemTitle__link[href]")
        city_label = location_card.select_one(".MetroListPlace__regionName")
        if link and city_label:
            try:
                cities[validate_listing_url(str(link["href"]))] = parse_city(city_label.get_text())
            except ValueError:
                continue
    return cities


def _visible_prices(
    locations: BeautifulSoup,
    primary: CarListing | None,
) -> dict[str, int | None]:
    """Сохраняет видимые цены, включая явно неподтверждённые значения.

    :param locations: Допустимые места поиска.
    :param primary: Карточка объявления или None, если она недоступна.
    :returns: Видимые цены по объявлениям, если указаны.
    """
    visible_prices: dict[str, int | None] = {}
    for listing_card in locations.select('[class*="ListingItemUniversal-"]'):
        link = listing_card.select_one("a.ListingItemTitle__link[href]")
        price_node = listing_card.select_one('[class*="ListingItemUniversalPrice-"]')
        if link and price_node:
            try:
                visible_prices[validate_listing_url(str(link["href"]))] = _visible_price(price_node)
            except ValueError:
                continue
    if primary is not None:
        price_node = locations.select_one('[class*="PriceUsedOfferNew-"]')
        if price_node is not None and primary.source_url:
            visible_prices[primary.source_url] = _visible_price(price_node)
    return visible_prices


def _apply_vehicle_facts(
    listing: CarListing,
    facts: VehicleFactsParser,
    locations: BeautifulSoup,
    is_primary: bool,
) -> None:
    """Заполняет характеристики из своей строки или основной страницы без рекомендаций.

    :param listing: Карточка объявления.
    :param facts: Подтверждённые сведения.
    :param locations: Допустимые места поиска.
    :param is_primary: Признак основного варианта.
    """
    card = facts.cards.get(listing.source_url or "")
    attributes: dict[str, str] = {}
    text = None
    if card:
        text, fields = card
        subtitle = fields.get("ListingItemUniversalSpecs__subtitle-", "")
        equipment = fields.get("ListingItemUniversalSpecs__complectationValue-")
        if equipment:
            attributes["Комплектация"] = equipment
        if "•" in subtitle:
            attributes["Цвет"] = subtitle.rsplit("•", 1)[-1].strip()
    elif is_primary:
        attributes = {key: value for key, value in facts.attributes.items()}
        text = " ".join(facts.rows + facts.heading)
        listing.description_original = _seller_description(locations) or "\n".join(
            facts.description
        )
        listing.equipment = list(dict.fromkeys(facts.equipment + _seller_equipment(locations)))
        status = locations.select_one(".CardHead__infoItem.CardHead__year")
        if status and status.get_text(" ", strip=True).casefold() == "новый":
            listing.extra["vehicle_condition"] = "new"
        if facts.heading:
            attributes["Заголовок"] = " ".join(facts.heading)
    if text:
        for key, value in extract_vehicle_facts(text).items():
            setattr(listing, key, value)
        liters = re.search(r"(\d+[.,]\d+)\s*л\b", text)
        if liters:
            listing.extra["engine_volume_display"] = liters[1].replace(".", ",") + " л"
        listing.originals["public_vehicle_specs"] = text
    if attributes.get("Цвет"):
        listing.color = attributes["Цвет"]
    if attributes.get("Комплектация"):
        listing.extra["equipment_display"] = attributes["Комплектация"]
    json_attributes: dict[str, JsonValue] = {key: value for key, value in attributes.items()}
    listing.extra["attributes"] = json_attributes
    listing.originals["public_vehicle_attributes"] = json_attributes
    listing.extra["country_assumption"] = "seller_market"
    listing.extra["physical_location_verified"] = False


def parse_auto_ru_html(html: str, *, page_url: str | None = None) -> list[CarListing]:
    """Разбирает JSON-LD и HTML, отклоняя карточки с явной отметкой о продаже.

    :param html: Исходная разметка страницы.
    :param page_url: Адрес страницы для разрешения ссылок.
    :returns: Карточки объявлений в порядке выдачи.
    """
    locations = BeautifulSoup(html, "html.parser")
    for hidden in locations.select('script, style, [hidden], [aria-hidden="true"]'):
        hidden.decompose()
    _check_sale_status(locations, page_url)
    try:
        listings = parse_jsonld_listings(html)
    except InvalidListing:
        return _visible_listings(locations, page_url)
    if not listings and "ListingItemUniversal-" in html:
        return _visible_listings(locations, page_url)
    facts = VehicleFactsParser()
    facts.feed(html)
    primary = _primary_listing(listings, page_url)
    cities = _listing_cities(locations)
    primary_city = locations.select_one(
        ".CardSellerNamePlace2__address .MetroListPlace__regionName"
    )
    visible_prices = _visible_prices(locations, primary)
    # Visible prices override JSON-LD, which can contain a conditional discounted price.
    listings = [
        item
        for item in listings
        if item.source_url not in visible_prices or visible_prices[item.source_url] is not None
    ]
    for listing in listings:
        visible_price = visible_prices.get(listing.source_url or "")
        if visible_price is not None:
            listing.price = Decimal(visible_price)
        if listing is primary and (catalog_specs := _catalog_specs(locations)):
            listing.extra["catalog_specs"] = cast(JsonValue, catalog_specs)
        listing.city = cities.get(listing.source_url or "")
        if listing is primary and primary_city:
            listing.city = parse_city(primary_city.get_text())
        if listing is primary:
            _read_detail_seller(locations, listing)
        _apply_vehicle_facts(listing, facts, locations, listing is primary)
    return listings
