"""Подготовка галереи и рендеринг PDF по стандарту АСТ."""

import io
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote, urlparse

from weasyprint import HTML, default_url_fetcher

from app.documents.cover import STANDARD, cover_fields, cover_html, price_fields
from app.documents.pdf import append_company_details
from app.documents.photos import proposal_photo
from app.documents.vehicle import display_model as display_model
from app.documents.vehicle import display_trim as display_trim
from app.documents.vehicle import display_vehicle as display_vehicle
from app.documents.vehicle import hero_trim as hero_trim
from app.documents.vehicle import proposal_features as proposal_features
from app.domain.errors import InvalidDocument
from app.domain.quote_contacts import QuoteContacts
from app.offers.models import OfferCandidate
from app.quotes.models import QuoteBranding


def proposal_photos(urls: list[str]) -> list[bytes | None]:
    """Загружает до шести разных фотографий из объявления."""
    images: list[bytes | None] = []
    for url in urls[:16]:
        if (image := proposal_photo([url])) is not None and image not in images:
            images.append(image)
        if len(images) == 6:
            break
    return images


def _gallery(images: list[bytes | None]) -> list[bytes]:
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


def _asset_fetcher(images: list[bytes]) -> Callable[..., dict[str, object]]:
    """Ограничивает загрузку ресурсов вложенными фото и файлами стандарта."""
    root = STANDARD.resolve()

    def local_fetch(url: str, **kwargs: object) -> dict[str, object]:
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
    """Формирует PDF и по запросу добавляет реквизиты только к фирменному КП."""
    listing = candidate.listing
    gallery = _gallery(proposal_photos(listing.photos) if images is None else images)
    price, price_note = price_fields(total, fixed_price)
    fields = cover_fields(candidate, images, price, price_note)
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
