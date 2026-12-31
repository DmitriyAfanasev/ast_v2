"""Подготовка галереи и рендеринг PDF по стандарту АСТ."""

from collections.abc import Callable
from decimal import Decimal
from mimetypes import guess_type
from pathlib import Path
from typing import TypedDict
from urllib.parse import unquote, urlparse

from weasyprint import HTML, urls

from app.documents.cover import STANDARD, cover_fields, cover_html, price_fields
from app.documents.pdf import append_company_details
from app.documents.photos import proposal_photo
from app.domain.errors import InvalidDocument
from app.domain.quote_contacts import QuoteContacts
from app.offers.models import OfferCandidate
from app.offers.vehicle import display_model as display_model
from app.offers.vehicle import display_trim as display_trim
from app.offers.vehicle import display_vehicle as display_vehicle
from app.offers.vehicle import hero_trim as hero_trim
from app.offers.vehicle import proposal_features as proposal_features
from app.quotes.models import QuoteBranding


def proposal_photos(urls: list[str]) -> list[bytes | None]:
    """Загружает до шести разных фотографий из объявления.

    :param urls: Адреса ресурсов в порядке обхода.
    :returns: Снимки по позициям или None при ошибке загрузки.
    """
    images: list[bytes | None] = []
    for url in urls[:16]:
        if (image := proposal_photo([url])) is not None and image not in images:
            images.append(image)
        if len(images) == 6:
            break
    return images


def _gallery(images: list[bytes | None]) -> list[bytes]:
    """Собирает обложку и до пяти разных снимков для галереи.

    :param images: Снимки в порядке обработки.
    :returns: Содержимое файлов в порядке обработки.
    :raises InvalidDocument: Невозможно создать КП без основного фото автомобиля.
    """
    if not images or not images[0]:
        raise InvalidDocument("Невозможно создать КП без основного фото автомобиля")
    unique_images = [images[0]]
    for photo in images[1:]:
        if photo is not None and photo not in unique_images:
            unique_images.append(photo)
        if len(unique_images) == 6:
            break
    return unique_images


class _LegacyAsset(TypedDict):
    """Формат ресурса для WeasyPrint 63–67.

    :ivar string: Содержимое файла в байтах.
    :ivar mime_type: Тип содержимого для выбора декодера.
    """

    string: bytes
    mime_type: str


type _AssetResponse = urls.URLFetcherResponse | _LegacyAsset


def _asset_response(url: str, data: bytes, mime_type: str) -> _AssetResponse:
    """Упаковывает ресурс в формат установленной версии WeasyPrint.

    :param url: Адрес ресурса из HTML или CSS.
    :param data: Содержимое ресурса без перекодирования.
    :param mime_type: Тип содержимого для отрисовки.
    :returns: Ответ загрузчика с исходными байтами и типом содержимого.
    """
    if hasattr(urls, "URLFetcherResponse"):
        return urls.URLFetcherResponse(url, data, {"Content-Type": mime_type})
    return _LegacyAsset(string=data, mime_type=mime_type)


def _asset_fetcher(images: list[bytes]) -> Callable[[str], _AssetResponse]:
    """Ограничивает загрузку ресурсов вложенными фото и файлами стандарта.

    :param images: Фотографии в порядке размещения в галерее.
    :returns: Загрузчик локальных ресурсов шаблона.
    """
    root = STANDARD.resolve()

    def local_fetch(url: str) -> _AssetResponse:
        """Загружает один разрешённый ресурс для WeasyPrint.

        :param url: Адрес фотографии галереи или локального файла шаблона.
        :returns: Содержимое ресурса с указанием его типа.
        :raises InvalidDocument: Адрес не относится к галерее или каталогу стандарта.
        :raises OSError: Локальный файл недоступен для чтения.
        """
        if url.startswith("https://proposal.invalid/photo-") and url.endswith(".jpg"):
            number = url.removeprefix("https://proposal.invalid/photo-").removesuffix(".jpg")
            if number.isdigit() and int(number) < len(images):
                return _asset_response(url, images[int(number)], "image/jpeg")
        parsed = urlparse(url)
        path = Path(unquote(parsed.path)).resolve()
        if parsed.scheme != "file" or parsed.netloc or not path.is_relative_to(root):
            raise InvalidDocument("Only packaged standard assets are permitted")
        if path == root / "assets" / "photo-placeholder.svg":
            placeholder = (
                '<svg xmlns="http://www.w3.org/2000/svg" width="600" height="400">'
                '<rect width="600" height="400" fill="#d5d9df"/>'
                '<text x="300" y="205" text-anchor="middle" fill="#596273" '
                'font-family="sans-serif" font-size="25">Фото недоступно</text></svg>'
            ).encode()
            return _asset_response(url, placeholder, "image/svg+xml")
        mime_type = guess_type(path.name)[0] or "application/octet-stream"
        return _asset_response(url, path.read_bytes(), mime_type)

    return local_fetch


def render_offer(
    candidate: OfferCandidate,
    total: Decimal,
    images: list[bytes | None] | None = None,
    *,
    fixed_price: bool = False,
    branding: QuoteBranding = QuoteBranding.AST,
    include_company_details: bool = False,
    contacts: QuoteContacts | None = None,
) -> bytes:
    """Формирует PDF и по запросу добавляет реквизиты только к фирменному КП.

    :param candidate: Кандидат для подготовки КП.
    :param total: Итоговая стоимость в рублях.
    :param images: Снимки в порядке обработки.
    :param fixed_price: Задана ли цена вручную.
    :param branding: Вариант оформления КП.
    :param include_company_details: Добавлять ли страницу с реквизитами компании.
    :param contacts: Контакты менеджера или None без персональных данных.
    :returns: Готовый документ КП в формате PDF.
    """
    listing = candidate.listing
    gallery = _gallery(proposal_photos(listing.photos) if images is None else images)
    price, price_note = price_fields(total, fixed_price)
    fields = cover_fields(candidate, images, price, price_note)
    fields["BASE_EQUIPMENT"] = listing.extra.get("base_equipment")
    fields["BORROWED_EQUIPMENT_SOURCE"] = listing.extra.get("borrowed_equipment_source")
    if branding == QuoteBranding.ANONYMOUS:
        fields["COMPANY_NAME"] = ""
    features = proposal_features(listing)
    html = cover_html(fields, gallery, features, fixed_price, price, branding, contacts)
    content = HTML(
        string=html,
        base_url=str(STANDARD / "templates") + "/",
        url_fetcher=_asset_fetcher(gallery),
    ).write_pdf()
    if include_company_details and branding == QuoteBranding.AST:
        return append_company_details(content)
    return content
