"""Подготовка обложки и копии проверенного КП для менеджера."""

import io
from threading import Lock

import pymupdf
from PIL import Image

_pdf_lock = Lock()


def without_listing_links(content: bytes) -> bytes:
    """Убирает веб-ссылки на объявления из копии КП, сохраняя текст об оснащении."""
    with _pdf_lock, pymupdf.open(stream=content, filetype="pdf") as pdf:
        changed = False
        for page in pdf:
            redact = False
            for link in page.get_links():
                if not link.get("uri", "").lower().startswith(("https://", "http://")):
                    continue
                area = link["from"]
                page.delete_link(link)
                changed = True
                for label in page.search_for("Источник"):
                    if label.intersects(area):
                        page.add_redact_annot(label, fill=False)
                        redact = True
            if redact:
                page.apply_redactions(images=0, graphics=0)
        # Удаляем из PDF и недоступные после удаления аннотаций объекты с URL.
        return pdf.tobytes(garbage=4, deflate=True) if changed else content


def cover_image(content: bytes) -> bytes | None:
    """Извлекает крупное фото на первой странице, исключая логотип и ряд миниатюр."""
    # MuPDF не поддерживает одновременную работу из нескольких потоков.
    with _pdf_lock, pymupdf.open(stream=content, filetype="pdf") as pdf:
        if not len(pdf):
            return None
        page = pdf[0]
        blocks = page.get_text(
            "dict",
            clip=pymupdf.INFINITE_RECT(),
            flags=pymupdf.TEXT_PRESERVE_IMAGES,
        )["blocks"]
        for block in blocks:
            if block["type"] != 1:
                continue
            bounds = pymupdf.Rect(block["bbox"])
            if bounds.width >= page.rect.width / 2 and bounds.height >= page.rect.height / 6:
                return block["image"]
    return None


def preview_jpeg(content: bytes) -> bytes | None:
    """Возвращает уменьшенную обложку без метаданных или None для нечитаемого PDF."""
    try:
        photo = cover_image(content)
        if not photo:
            return None
        with Image.open(io.BytesIO(photo)) as image:
            image.thumbnail((800, 600))
            buffer = io.BytesIO()
            image.convert("RGB").save(buffer, "JPEG", quality=86)
            return buffer.getvalue()
    except (pymupdf.FileDataError, OSError, Image.DecompressionBombError):
        return None
