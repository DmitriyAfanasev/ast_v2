"""Проверка ссылок и разбор публичной страницы автомобиля на Авито."""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit

from pydantic import JsonValue, ValidationError
from scrapling import Selector

from app.domain.errors import InvalidListing
from app.domain.listing_data import LISTING_IN_STOCK_FIELD
from app.domain.publication import parse_publication_date
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_exclusions import SELLER_NAME_FIELD
from app.domain.taxonomy import normalize_brand, split_brand_model
from app.domain.urls import validate_public_url
from app.parsers.base import extract_seller_equipment, extract_vehicle_facts, mask_contacts
from app.parsers.location import parse_city
from app.parsers.normalization import parse_price
from app.providers.avito_catalog import avito_listing_model, avito_search_text

BASE_URL = "https://www.avito.ru"
MAX_PHOTOS = 30
SEARCH_ITEM_LINK = 'a[data-marker="item-title"][href], a[itemprop="url"][href]'
SEARCH_EMPTY = '[data-marker="search-results/empty"], [data-marker="catalog-serp/empty"]'
SEARCH_EMPTY_TEXT = re.compile(r"ничего не (?:найдено|нашли)|объявлений не найдено", re.I)
VIDEO_SELECTOR = (
    'video, [itemprop="video"], [data-marker*="video"], [data-type="video"], '
    '[aria-label*="видео"], [aria-label*="Видео"], [title="Видео"], [alt="Видео"], '
    '[class^="video-"], [class*=" video-"], [class*="videoPreview"], [class*="videoPlayer"]'
)
LISTING_HOSTS = frozenset({"www.avito.ru", "avito.ru", "m.avito.ru"})
_PATH = re.compile(
    r"/[a-z0-9_-]+/avtomobili/[a-z0-9_-]+(?:\.[a-z0-9_-]+)*_[0-9]{6,12}",
    re.I | re.ASCII,
)


def build_search_url(
    filters: CarSearchFilters,
    *,
    city_slug: str | None = None,
    page: int = 1,
) -> str:
    """Кодирует уточнённую модель и поколение в публичном поиске автомобилей Авито."""
    region = city_slug or "rossiya"
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,99}", region):
        raise InvalidListing("Некорректный регион Авито")
    params = {"q": avito_search_text(filters)}
    if filters.sort_by_price:
        params["s"] = "1"
    if page > 1:
        params["p"] = str(page)
    return f"{BASE_URL}/{region}/avtomobili?{urlencode(params)}"


def _catalog_key(value: str) -> str:
    """Сравнивает слова запроса и сегменты каталога без учёта регистра и разделителей."""
    return re.sub(r"[\s/_-]+", " ", value.casefold()).strip()


def is_search_destination(requested: str, actual: str) -> bool:
    """Разрешает канонизацию выдачи Авито без смены региона, запроса и страницы."""
    origin = urlsplit(requested)
    if not re.fullmatch(r"/[a-z0-9_-]+/avtomobili", origin.path):
        return False
    try:
        target = urlsplit(validate_public_url(actual, {"www.avito.ru"}))
    except InvalidListing:
        return False
    path = target.path.removesuffix("/")
    if origin.path == "/rossiya/avtomobili" and path.startswith("/all/"):
        path = "/rossiya/" + path.removeprefix("/all/")
    if path != origin.path and not path.startswith(origin.path + "/"):
        return False
    suffix = path[len(origin.path) :]
    if not re.fullmatch(r"(?:/[a-zA-Z0-9][a-zA-Z0-9_-]*){0,2}", suffix) or _PATH.fullmatch(path):
        return False
    expected = parse_qs(origin.query, keep_blank_values=True)
    received = parse_qs(target.query, keep_blank_values=True)
    if received.get("p", ["1"]) != expected.get("p", ["1"]):
        return False
    # При переходе на общероссийскую выдачу Авито может убрать сортировку.
    # AvitoSearchProvider сам сортирует собранные карточки до ограничения их числа.
    omitted_price_sort = (
        origin.path == "/rossiya/avtomobili"
        and target.path.removesuffix("/") == "/all/avtomobili"
        and expected.get("s") == ["1"]
        and "s" not in received
    )
    if received.get("s") != expected.get("s") and not omitted_price_sort:
        return False
    query = expected.get("q")
    if not query or len(query) != 1 or not query[0]:
        return False
    # В каталоге марка и модель могут заменить q, например /bmw/x5-ASg…
    catalog = _catalog_key(suffix.partition("-ASg")[0])
    key = _catalog_key(query[0])
    if "q" not in received:
        return bool(catalog) and catalog == key
    if [value.casefold() for value in received["q"]] != [query[0].casefold()]:
        return False
    return not suffix or catalog == key or key.startswith(catalog + " ")


def validate_listing_url(value: str) -> str:
    """Возвращает каноническую ссылку на автомобиль Avito или отклоняет её."""
    absolute = urljoin(BASE_URL, value) if value.startswith("/") else value
    parts = urlsplit(validate_public_url(absolute))
    if parts.hostname not in LISTING_HOSTS:
        raise InvalidListing("Нужна ссылка на автомобиль Avito")
    path = parts.path.removesuffix("/")
    if not _PATH.fullmatch(path):
        raise InvalidListing("Некорректная ссылка на автомобиль Avito")
    return urlunsplit(("https", "www.avito.ru", path, "", ""))


def _value(page: Selector, selector: str) -> str:
    """Читает значение микроразметки или видимый текст одного поля."""
    tag = page.css(selector).first
    if tag is None:
        return ""
    return " ".join((tag.attrib.get("content") or tag.get_all_text(" ", strip=True)).split())


@dataclass(frozen=True)
class AvitoSearchPage:
    """Содержит объявления одной страницы и признак доступности следующей."""

    listings: list[CarListing]
    has_next: bool


def _search_item(item: Selector) -> CarListing:
    """Извлекает данные одного результата без подстановки параметров заявки."""
    link = item.css(SEARCH_ITEM_LINK).first
    if link is None:
        raise InvalidListing("У объявления Авито нет ссылки")
    url = validate_listing_url(link.attrib["href"])
    item_id = url.rsplit("_", 1)[1]
    if item.attrib.get("data-item-id", item_id) != item_id:
        raise InvalidListing("Ссылка Авито ведёт на другое объявление")
    title = _value(item, '[data-marker="item-title"], [itemprop="name"]')
    title = title or link.attrib.get("title", "") or _value(item, "h2, h3")
    brand, model = _identity({}, {}, title)
    price = _value(item, '[itemprop="price"]') or _value(item, '[data-marker="item-price"]')
    amount = Decimal(0)
    if re.fullmatch(r"[\d\s.,]{1,24}(?:\s*(?:₽|руб\.?|RUB))?", price, re.I):
        amount, _ = parse_price(price, "RUB", country="RU")
    year = re.search(r",\s*((?:19|20)\d{2})\b", title)
    distance = re.search(r",\s*(\d[\d ]{0,12})\s*км\b", title, re.I)
    city = _value(item, '[itemprop="addressLocality"], [data-marker="item-address"]')
    date = _value(item, '[data-marker="item-date"], [itemprop="datePosted"]')
    listing = CarListing(
        source="avito",
        source_url=url,
        external_id=item_id,
        title=title,
        brand=brand,
        model=model,
        country="RU",
        currency="RUB",
        price=amount,
        city=parse_city(city),
        year=int(year[1]) if year else None,
        mileage_km=int(distance[1].replace(" ", "")) if distance else None,
        published_at=parse_publication_date(date),
    )
    return listing.model_copy(update={"model": avito_listing_model(listing)})


def parse_avito_search(page: Selector) -> AvitoSearchPage:
    """Отличает подтверждённую пустую выдачу от неизвестной или повреждённой разметки."""
    empty = _value(page, SEARCH_EMPTY)
    headings = " ".join(page.css("h1::text, h2::text, h3::text").getall())
    if empty or SEARCH_EMPTY_TEXT.search(headings):
        return AvitoSearchPage([], False)
    listings: dict[str, CarListing] = {}
    for item in page.css('[data-marker="item"]'):
        try:
            listing = _search_item(item)
        except (InvalidListing, ValidationError):
            continue
        listings.setdefault(listing.external_id, listing)
    if not listings:
        raise InvalidListing("Не удалось разобрать выдачу Авито")
    more = page.css('a[data-marker="pagination-button/nextPage"][href], a[rel="next"][href]')
    return AvitoSearchPage(list(listings.values()), bool(more))


def _attributes(page: Selector) -> dict[str, str]:
    """Собирает подписанные характеристики автомобиля из блока параметров."""
    attributes = {}
    for row in page.css('[data-marker="item-view/item-params"] li'):
        text = " ".join(row.get_all_text(" ", strip=True).split())
        key, separator, value = text.partition(":")
        if key.strip() in {"VIN или номер кузова", "VIN", "Госномер"}:
            continue
        if separator and key.strip() and value.strip():
            attributes[key.strip()] = mask_contacts(value.strip())
    if "Тип кузова" in attributes:
        attributes.setdefault("Кузов", attributes["Тип кузова"])
    return attributes


def _product(page: Selector, item_id: str) -> dict[str, JsonValue]:
    """Ищет основную карточку JSON-LD, исключая вложенные подборки других машин."""
    candidates = []
    mismatched = False
    for raw in page.css('script[type="application/ld+json"]::text').getall():
        try:
            document = json.loads(raw)
        except json.JSONDecodeError:
            continue
        nodes = document.get("@graph", document) if isinstance(document, dict) else document
        for node in nodes if isinstance(nodes, list) else [nodes]:
            if not isinstance(node, dict) or node.get("@type") not in ("Product", "Car", "Vehicle"):
                continue
            offer = node.get("offers")
            url = node.get("url") or (offer.get("url") if isinstance(offer, dict) else None)
            if isinstance(url, str):
                try:
                    canonical = validate_listing_url(url)
                except InvalidListing:
                    continue
                if canonical.endswith("_" + item_id):
                    return node
                mismatched = True
            else:
                candidates.append(node)
    if mismatched:
        raise InvalidListing("Авито вернуло другое объявление")
    return candidates[0] if len(candidates) == 1 else {}


def _name(value: JsonValue) -> str:
    """Извлекает строковое имя марки или модели из JSON-LD."""
    if isinstance(value, dict):
        value = value.get("name")
    return value.strip() if isinstance(value, str) else ""


def _identity(attrs: dict[str, str], product: dict[str, JsonValue], title: str) -> tuple[str, str]:
    """Отделяет название автомобиля от объёма двигателя, коробки, года и пробега."""
    brand = attrs.get("Марка") or _name(product.get("brand"))
    model = attrs.get("Модель") or _name(product.get("model"))
    label = re.split(
        r",\s*(?:19|20)\d{2}\b|\s+(?:\d+[.,]\d+\w*\s+)?(?:AT|MT|AMT|CVT|DCT|АТ|МТ)\b",
        title,
        maxsplit=1,
        flags=re.I,
    )[0].strip()
    title_brand, title_model = split_brand_model(label)
    if title_model and (not brand or title_brand == normalize_brand(brand)):
        brand = title_brand
        model = model or title_model
    if not brand and model and label.casefold().endswith(" " + model.casefold()):
        brand = label[: -len(model)].strip()
    if brand:
        if not model and label.casefold().startswith(brand.casefold() + " "):
            model = label[len(brand) :].strip()
        model_brand, tail = split_brand_model(model)
        if tail and model_brand == normalize_brand(brand):
            model = tail
    elif label != title:
        brand, _, tail = label.partition(" ")
        model = model or tail
    if not brand or not model or brand.casefold() == model.casefold():
        raise InvalidListing("Авито не вернуло марку или модель")
    return brand, model


def _price(page: Selector, offer: dict[str, JsonValue]) -> tuple[Decimal, str]:
    """Читает цену карточки без ежемесячных платежей. Ноль оставляет ручной расчёт."""
    container = _value(page, '[data-marker="item-view/item-price-container"]')
    full_price = re.search(r"Цена без скидки\s*:?\s*(\d[\d ]*)\s*₽", container, re.I)
    if full_price:
        return parse_price(full_price[1], "RUB", country="RU")
    if "без скидки" in container.casefold():
        return Decimal(0), "RUB"
    price = (
        _value(page, '[data-marker="item-view/item-price"] [itemprop="price"]')
        or _value(page, 'meta[property="product:price:amount"], head meta[itemprop="price"]')
        or offer.get("price")
        or _value(page, '[data-marker="item-view/item-price"]')
    )
    currency = _value(
        page,
        'meta[property="product:price:currency"], head meta[itemprop="priceCurrency"], '
        '[data-marker="item-view/item-price-container"] [itemprop="priceCurrency"]',
    )
    currency = currency or _name(offer.get("priceCurrency")) or "RUB"
    if not re.fullmatch(r"[\d\s.,]{1,24}(?:\s*(?:₽|руб\.?|RUB))?", str(price), re.I):
        return Decimal(0), "RUB"
    try:
        return parse_price(price, currency, country="RU")
    except InvalidListing:
        return Decimal(0), "RUB"


def _city(page: Selector) -> str | None:
    """Читает адрес карточки отдельно от станций метро и пунктов доставки."""
    address = page.xpath(
        '//*[@id="item-view-address"]//h2/following-sibling::*[1]//text()[normalize-space()]',
    ).get()
    return (
        parse_city(_value(page, '[itemprop="addressLocality"]'))
        or parse_city(address)
        or parse_city(_value(page, '[data-marker="delivery/location"]'))
    )


def _image_url(raw: str) -> str | None:
    """Приводит адрес кадра или обложки видео к единому виду для сравнения."""
    try:
        url = validate_public_url("https:" + raw if raw.startswith("//") else raw)
    except InvalidListing:
        return None
    if re.fullmatch(r"(?:[a-z0-9-]+\.)*img\.avito\.(?:st|ru)", urlsplit(url).hostname or ""):
        return url
    return None


def _thumbnail_urls(video: dict[str, JsonValue]) -> set[str]:
    """Читает один или несколько адресов обложки из объекта видео JSON-LD."""
    thumbnail = video.get("thumbnailUrl")
    values = thumbnail if isinstance(thumbnail, list) else [thumbnail]
    return {value for value in values if isinstance(value, str)}


def _video_posters(page: Selector, video: JsonValue) -> set[str]:
    """Собирает обложки из разметки плеера и JSON-LD, включая списки миниатюр."""
    posters: set[str] = set()
    for marker in page.css(VIDEO_SELECTOR):
        for tag in [marker, *marker.css("img, video[poster]")]:
            for name in ("poster", "src", "data-src"):
                if source := tag.attrib.get(name):
                    posters.add(source)
    for item in video if isinstance(video, list) else [video]:
        if isinstance(item, dict):
            posters.update(_thumbnail_urls(item))
    return posters


def _photos(
    page: Selector,
    product: dict[str, JsonValue],
    gallery_urls: Sequence[str],
    video_urls: Sequence[str],
) -> list[str]:
    """Выбирает до 30 уникальных HTTPS-фотографий с серверов изображений Авито."""
    urls = list(gallery_urls)
    posters = _video_posters(page, product.get("video"))
    posters.update(video_urls)
    images = product.get("image")
    for image in images if isinstance(images, list) else [images]:
        if isinstance(image, dict):
            if image.get("@type") == "VideoObject":
                posters.update(_thumbnail_urls(image))
                continue
            image = image.get("contentUrl") or image.get("url")
        if isinstance(image, str):
            urls.append(image)
    gallery = '[data-marker="item-view/main-gallery"]'
    slides = page.css(f"{gallery} #gallery-slider img[src]")
    if not slides:
        slides = page.css(f'{gallery} img, [data-marker^="image-preview"] img')
    other_images = page.css(
        '[data-marker^="image-frame"] img, meta[property="og:image"], meta[itemprop="image"]',
    )
    for tag in [*slides, *other_images]:
        attrs = tag.attrib
        urls.append(str(attrs.get("content") or attrs.get("data-src") or attrs.get("src") or ""))
    excluded = {_image_url(raw) for raw in posters}
    photos: list[str] = []
    for raw in urls:
        url = _image_url(raw)
        if url and url not in excluded and url not in photos:
            photos.append(url)
            if len(photos) == MAX_PHOTOS:
                break
    return photos


def parse_avito_listing(
    page: Selector,
    *,
    page_url: str,
    gallery_urls: Sequence[str] = (),
    equipment_options: Sequence[str] = (),
    video_urls: Sequence[str] = (),
) -> CarListing:
    """Разбирает одну карточку и отклоняет несовпадающий номер объявления."""
    url = validate_listing_url(page_url)
    item_id = url.rsplit("_", 1)[1]
    for tag in page.css('link[rel="canonical"][href], meta[property="og:url"][content]'):
        reference = str(tag.attrib.get("href") or tag.attrib.get("content"))
        if not validate_listing_url(reference).endswith("_" + item_id):
            raise InvalidListing("Авито вернуло другое объявление")
    product = _product(page, item_id)
    raw_offer = product.get("offers")
    offer = raw_offer if isinstance(raw_offer, dict) else {}
    attrs = _attributes(page)
    title = (
        _value(page, '[data-marker="item-view/title-info"]')
        or _value(page, "h1")
        or _name(product.get("name"))
    )
    brand, model = _identity(attrs, product, title)
    price, currency = _price(page, offer)
    description = page.css(
        '[data-marker="item-view/item-description"], [data-marker="item-description/text"], '
        '[data-marker="item-description/html"], div[itemprop="description"]',
    ).first
    text = mask_contacts(
        description.get_all_text("\n", strip=True)
        if description
        else _name(product.get("description")),
    )
    facts = extract_vehicle_facts("\n".join(f"{key} {value}" for key, value in attrs.items()))
    # В характеристиках электромобиля километры также указывают запас хода.
    facts.pop("mileage_km", None)
    distance_km = re.fullmatch(r"(\d[\d ]{0,12})\s*км", attrs.get("Пробег", ""), re.I)
    if not distance_km:
        distance_km = re.search(r",\s*(\d[\d ]{0,12})\s*км\b", title)
    if distance_km:
        facts["mileage_km"] = int(distance_km[1].replace(" ", ""))
    year = re.search(r",\s*((?:19|20)\d{2})\b", title)
    if year:
        facts.setdefault("year", int(year[1]))
    model_date = str(product.get("vehicleModelDate") or product.get("productionDate") or "")
    if re.fullmatch(r"(?:19|20)\d{2}(?:-\d{2}-\d{2})?", model_date):
        facts.setdefault("year", int(model_date[:4]))
    mileage = product.get("mileageFromOdometer")
    if isinstance(mileage, dict) and mileage.get("unitCode") == "KMT":
        distance = str(mileage.get("value"))
        if re.fullmatch(r"\d{1,9}", distance):
            facts.setdefault("mileage_km", int(distance))
    extra: dict[str, JsonValue] = {"attributes": dict(attrs)}
    seller = _name(offer.get("seller")) or _value(
        page,
        '[data-marker="seller-info/name"], [data-marker="seller-info/link"]',
    )
    if seller:
        extra[SELLER_NAME_FIELD] = mask_contacts(seller)
    availability = _name(offer.get("availability")).rsplit("/", 1)[-1].casefold()
    if availability in {"outofstock", "preorder", "soldout", "discontinued", "backorder"} or (
        attrs.get("Наличие", "").casefold() in {"под заказ", "на заказ", "нет в наличии", "в пути"}
    ):
        extra[LISTING_IN_STOCK_FIELD] = False
    date = _name(product.get("datePosted")) or _value(
        page,
        '[data-marker="item-view/item-date"], [itemprop="datePosted"]',
    )
    caption = page.css('[data-marker="item-view/main-gallery"] img::attr(alt)').get() or ""
    caption = " ".join(caption.split())
    city = _city(page)
    vehicle_title = title.removesuffix(" Новый")
    if vehicle_title and vehicle_title in caption:
        if caption.startswith("Новый "):
            extra["vehicle_condition"] = "new"
        if not city and (location := re.search(r"руб\.,\s*(.+)$", caption)):
            city = parse_city(location[1])
    if trim := attrs.get("Комплектация"):
        extra["equipment_display"] = trim
    liters = attrs.get("Объём двигателя") or attrs.get("Объем двигателя", "")
    if volume := re.search(r"(\d+(?:[.,]\d+)?)\s*л\b", liters):
        extra["engine_volume_display"] = volume[1].replace(".", ",") + " л"
    try:
        listing = CarListing.model_validate(
            {
                "source": "avito",
                "external_id": item_id,
                "source_url": url,
                "title": title,
                "brand": brand,
                "model": model,
                "country": "RU",
                "city": city,
                "published_at": parse_publication_date(date),
                "price": price,
                "currency": currency,
                "color": attrs.get("Цвет") or _name(product.get("color")) or None,
                "description_original": text,
                "equipment": list(
                    dict.fromkeys(
                        [*extract_seller_equipment(text.splitlines()), *equipment_options],
                    )
                ),
                "photos": _photos(page, product, gallery_urls, video_urls),
                "extra": extra,
                **facts,
            },
        )
    except ValidationError as exc:
        raise InvalidListing("Авито вернуло некорректные данные автомобиля") from exc
    refined = avito_listing_model(listing)
    if refined == listing.model:
        return listing
    return listing.model_copy(update={"model": refined})
