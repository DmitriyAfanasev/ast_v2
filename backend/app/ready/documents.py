"""Выпуск проверенных документов и локальная выгрузка с индексом."""

import csv
import hashlib
import io
import os
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pymupdf
from PIL import Image, ImageOps

from app.documents.offer import STANDARD, proposal_features, render_offer
from app.domain.errors import InvalidDocument
from app.domain.publication import RECENT_DAYS
from app.domain.seller_exclusions import seller_key
from app.ready.demand import ZONE
from app.ready.models import Info, Profile, Strict, Terms
from app.ready.selection import Pick, Selection
from app.ready.sources import Feed
from app.services.equipment_enrichment import MIN_PROPOSAL_FEATURES
from app.services.photo_review import PhotoReview, ReviewedPhotos, select_cover

OFFER_LIFETIME = timedelta(days=7)


class Document(Strict):
    """Соединяет PDF, условия отзыва и сведения для сайта."""

    info: Info
    path: str
    vehicle: str
    listing: str
    seller: str
    price: Decimal
    total: Decimal
    checked: datetime
    expires: datetime
    content: bytes

    @property
    def checksum(self) -> str:
        """Возвращает контрольную сумму итогового файла."""
        return hashlib.sha256(self.content).hexdigest()


def cover(pick: Pick, feed: Feed) -> ReviewedPhotos:
    """Сверяет хеш одобренной обложки и декодирует её без метаданных."""
    card = pick.card
    digest = card.photo_sha256
    review = PhotoReview(card.cover_verified, card.cover_verified, False, [])
    if not digest or select_cover([0], [review]) is None:
        raise InvalidDocument("Нет подтверждения обложки")
    raw = feed.photo(digest)
    if len(raw) > 12_000_000 or hashlib.sha256(raw).hexdigest() != digest:
        raise InvalidDocument("Обложка изменилась")
    with Image.open(io.BytesIO(raw)) as photo:
        if photo.width * photo.height > 24000000 or min(photo.size) < 300:
            raise InvalidDocument("Размер фото вне лимита")
        image = ImageOps.exif_transpose(photo).convert("RGB")
        image.thumbnail((1600, 1200))
        data = io.BytesIO()
        image.save(data, format="JPEG", quality=90)
    return ReviewedPhotos([data.getvalue()])


def stamp(
    raw: bytes,
    info: Info,
    checked: datetime,
    expires: datetime,
) -> bytes:
    """Добавляет отдельную полосу со сроком, не перекрывая стандартный макет."""
    date = checked.astimezone(ZONE)
    prefix = "ДЕМО   •   " if info.demo else ""
    caption = (
        f"{prefix}Проверено {date:%d.%m.%Y %H:%M}   •   "
        f"До {expires.astimezone(ZONE):%d.%m.%Y %H:%M} по Самаре   •   {info.version}"
    )
    with pymupdf.open(stream=raw, filetype="pdf") as source, pymupdf.open() as pdf:
        for original in source:
            rect = original.rect
            page = pdf.new_page(width=rect.width, height=rect.height + 25)
            page.show_pdf_page(rect, source, original.number)
            for link in original.get_links():
                if link["kind"] == pymupdf.LINK_URI and link["uri"].startswith("https://"):
                    page.insert_link(link)
            page.draw_rect((0, rect.height, rect.width, rect.height + 25), fill=(0.09, 0.15, 0.22))
            page.insert_text(
                (16, rect.height + 16),
                caption,
                fontname="validity",
                fontfile=str(STANDARD / "assets/fonts/Inter.ttf"),
                fontsize=9,
                color=(1, 1, 1),
            )
        return pdf.tobytes(garbage=4, deflate=True)


def render(
    pick: Pick,
    info: Info,
    path: str,
    feed: Feed,
    recent_days: int,
    reviewed: ReviewedPhotos | None = None,
) -> Document:
    """Формирует одно обезличенное КП с проверкой оснащения."""
    card = pick.card
    assert card.price and card.seller
    if not card.published:
        raise InvalidDocument("Неизвестна дата публикации")
    expires = min(
        card.observed + OFFER_LIFETIME,
        card.published + timedelta(days=min(recent_days, RECENT_DAYS)),
    )
    if len(proposal_features(pick.candidate.listing)) < MIN_PROPOSAL_FEATURES:
        raise InvalidDocument("Недостаточно подтверждённых опций")
    raw = render_offer(pick.candidate, pick.total, reviewed or cover(pick, feed))
    return Document(
        info=info,
        path=path,
        vehicle=pick.vehicle,
        listing=pick.listing,
        seller=seller_key(card.seller),
        price=card.price,
        total=pick.total,
        checked=card.observed,
        expires=expires,
        content=stamp(raw, info, card.observed, expires),
    )


def issue(
    selection: Selection,
    profile: Profile,
    terms: Terms,
    run: int,
    feed: Feed,
    galleries: dict[str, ReviewedPhotos] | None = None,
) -> list[Document]:
    """Достаёт резерв при браке фото, недостатке оснащения и вероятном дубле."""
    documents: list[Document] = []
    seen: set[tuple[str | None, ...]] = set()
    for pick in selection.available:
        c = pick.card
        reviewed = galleries.get(pick.listing) if galleries else None
        if pick.source in terms.parsers and not reviewed:
            continue
        if any(d.vehicle == pick.vehicle for d in documents):
            continue
        signature = (c.photo_sha256, c.seller, c.trim, str(c.mileage), c.city)
        if all(signature) and signature in seen and not (c.vin or c.vehicle_key):
            selection.reasons["possible_duplicate"] += 1
            continue
        position = len(documents) + 1
        assert c.city and c.year and c.mileage is not None
        info = Info(
            brand=c.brand,
            model=profile.model,
            variant=c.variant,
            year=c.year,
            city=c.city,
            requested=profile.variant,
            geography=", ".join(profile.cities) or "Россия",
            mileage=c.mileage,
            trim=c.trim or "",
            color=c.color or "",
            interior=c.interior or "",
            vat=c.vat.value,
            vat_rate=terms.vat,
            source=pick.source,
            url=c.url,
            coverage=selection.coverage,
            admitted=c.published is None,
            demo=terms.demo,
            version=f"{terms.version}/{run}-{position}",
            depth=terms.depth,
            limited=bool(
                selection.reasons["depth_limit"]
                or selection.reasons["check_limit"]
                or selection.reasons["unverified"]
                or any(v not in ("ok", "empty") for v in selection.coverage.values())
            ),
        )
        path = f"pdf/{profile.id}/{run}/{position:02}.pdf"
        try:
            document = render(pick, info, path, feed, profile.recent_days, reviewed)
        except (InvalidDocument, OSError, Image.DecompressionBombError):
            selection.reasons["document"] += 1
            continue
        seen.add(signature)
        documents.append(document)
        if len(documents) == 3:
            break
    return documents


def safe(value: str) -> str:
    """Запрещает выполнение текстовых полей как табличных формул."""
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value


def replace(path: Path, data: bytes) -> None:
    """Переключает файл атомарно после завершения записи."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_bytes() == data:
        return
    temp = path.with_suffix("." + uuid4().hex + ".tmp")
    try:
        temp.write_bytes(data)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def export(root: Path, documents: list[Document]) -> None:
    """Пишет локальную копию выпуска, меняя индекс последним."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(
        [
            "Марка",
            "Модель",
            "Версия",
            "Регион поиска",
            "Город",
            "Год",
            "Пробег, км",
            "Кузов",
            "Салон",
            "Комплектация",
            "КП с НДС, ₽",
            "НДС в объявлении",
            "Проверено",
            "Действует до",
            "Источники",
            "Глубина",
            "Охват",
            "Дата допуска",
            "Объявление",
            "PDF",
        ]
    )
    for doc in documents:
        i = doc.info
        path = (root / doc.path).resolve()
        if not path.is_relative_to(root.resolve()):
            raise InvalidDocument("Путь вне каталога")
        replace(path, doc.content)
        date = doc.checked.astimezone(ZONE)
        writer.writerow(
            [
                safe(str(v))
                for v in [
                    i.brand,
                    i.model,
                    i.variant,
                    i.geography,
                    i.city,
                    i.year,
                    i.mileage,
                    i.color,
                    i.interior,
                    i.trim,
                    doc.total,
                    i.vat,
                    date.isoformat(),
                    doc.expires.astimezone(ZONE).isoformat(),
                    ", ".join(f"{k} {v}" for k, v in i.coverage.items()),
                    i.depth,
                    "ограничен" if i.limited else "по выгрузке",
                    i.admitted,
                    i.url,
                    doc.path,
                ]
            ]
        )
    replace(root / "index.csv", buffer.getvalue().encode("utf-8-sig"))
