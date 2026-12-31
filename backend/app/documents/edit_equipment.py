"""Чтение и изменение блока оснащения в сформированном КП."""

import hashlib
import json
from pathlib import Path

import pymupdf

from app.documents.pdf import PDF_LOCK, has_company_details

FONT = Path(__file__).resolve().parents[3] / "vendor/ast-kp-standard/assets/fonts/Inter.ttf"


class EquipmentEditError(Exception):
    """Сообщает о невозможности безопасно изменить блок оснащения."""


def _equipment_area(page: pymupdf.Page) -> tuple[pymupdf.Rect, str, pymupdf.Rect]:
    """Находит карточку и область её содержимого, отклоняя неизвестную раскладку.

    :param page: Страница документа PDF.
    :returns: Границы области, текст и прямоугольник размещения.
    :raises EquipmentEditError: Невозможно изменить оснащение в документе.
    """
    headings = [
        block
        for block in page.get_text("blocks")
        if "".join(block[4].split()).casefold()
        in {
            "оснащение",
            "техническиехарактеристики",
            "базовоеоснащениемодели",
            "оснащениепокаталогу",
        }
    ]
    if len(headings) != 1:
        raise EquipmentEditError("Не удалось определить блок оснащения в PDF")
    heading = pymupdf.Rect(headings[0][:4])
    cards = [
        item["rect"]
        for item in page.get_drawings()
        if item["rect"].contains(heading)
        and 150 < item["rect"].width < page.rect.width * 0.9
        and item["rect"].height > 40
    ]
    if not cards:
        raise EquipmentEditError("Не удалось определить границы блока оснащения")
    card = min(cards, key=lambda rect: rect.width * rect.height)
    body = pymupdf.Rect(card.x0 + 5, heading.y1 + 4, card.x1 - 5, card.y1 - 5)
    return heading, "".join(headings[0][4].split()).casefold(), body


def _printed_options(page: pymupdf.Page, body: pymupdf.Rect) -> list[str]:
    """Собирает переносы одного пункта по круглым маркерам двух колонок шаблона.

    :param page: Страница документа PDF.
    :param body: Границы области оснащения на странице.
    :returns: Опции для печати.
    """
    markers = [
        rect
        for drawing in page.get_drawings()
        if body.contains(rect := drawing["rect"])
        and 4 < rect.width < 7
        and abs(rect.width - rect.height) < 0.1
    ]
    if not markers:
        return page.get_text("text", clip=body).splitlines()
    options: list[str] = []
    middle = (body.x0 + body.x1) / 2
    for left, right in ((body.x0, middle), (middle, body.x1)):
        starts = sorted(rect.y0 - 4 for rect in markers if left <= rect.x0 < right)
        for top, bottom in zip(starts, starts[1:] + [body.y1]):
            area = pymupdf.Rect(left, top, right, bottom)
            options.append(" ".join(page.get_text("text", clip=area).split()))
    return options


def _vehicle_page(document: pymupdf.Document) -> pymupdf.Page:
    """Выбирает страницу автомобиля и отклоняет неизвестные многостраничные КП.

    :param document: Открытый PDF предложения.
    :returns: Страница с описанием автомобиля.
    :raises EquipmentEditError: Неизвестный формат страниц КП.
    """
    if len(document) != 1 and not has_company_details(document):
        raise EquipmentEditError("Неизвестный формат страниц КП")
    return document[0]


def _read_equipment(content: bytes) -> tuple[list[str], str]:
    """Возвращает видимые строки оснащения и версию PDF для проверки изменений.

    :param content: Содержимое документа.
    :returns: Опции оснащения и версия для контроля изменений.
    :raises EquipmentEditError: Не удалось прочитать PDF.
    """
    try:
        with pymupdf.open(stream=content, filetype="pdf") as document:
            page = _vehicle_page(document)
            heading, title, body = _equipment_area(page)
            if title == "техническиехарактеристики":
                return [], hashlib.sha256(content).hexdigest()
            stored = document.metadata.get("keywords", "")
            if stored.startswith("ast-equipment:"):
                try:
                    equipment = json.loads(stored.removeprefix("ast-equipment:"))
                    if isinstance(equipment, list) and all(
                        isinstance(item, str) for item in equipment
                    ):
                        return equipment, hashlib.sha256(content).hexdigest()
                except ValueError:
                    pass
            lines = [line.strip() for line in _printed_options(page, body)]
            equipment = [line for line in lines if line and line != "Оснащение требует уточнения"]
            return equipment, hashlib.sha256(content).hexdigest()
    except (pymupdf.FileDataError, pymupdf.EmptyFileError) as exc:
        raise EquipmentEditError("Не удалось прочитать PDF") from exc


def _edit_equipment(content: bytes, equipment: list[str]) -> bytes:
    """Заменяет текст оснащения, сохраняя остальные данные и отклоняя переполнение.

    :param content: Содержимое документа.
    :param equipment: Опции оснащения автомобиля.
    :returns: PDF с обновлённым оснащением.
    :raises EquipmentEditError: Не удалось прочитать PDF.
    """
    try:
        with pymupdf.open(stream=content, filetype="pdf") as document:
            page = _vehicle_page(document)
            heading, title, body = _equipment_area(page)
            # Перед изменением проверяем размещение на отдельной странице того же размера.
            with pymupdf.open() as preview:
                test_page = preview.new_page(width=page.rect.width, height=page.rect.height)
                _draw_equipment(test_page, body, equipment)
            if title != "оснащение":
                page.add_redact_annot(heading, fill=(1, 1, 1))
            page.add_redact_annot(body, fill=(1, 1, 1))
            page.apply_redactions(images=0, graphics=0, text=0)
            if title != "оснащение":
                page.insert_font(fontname="equipment", fontfile=str(FONT))
                page.insert_text(
                    (heading.x0, heading.y1 - 2),
                    "ОСНАЩЕНИЕ",
                    fontname="equipment",
                    fontsize=9,
                )
            _draw_equipment(page, body, equipment)
            metadata = document.metadata
            metadata["keywords"] = "ast-equipment:" + json.dumps(equipment, ensure_ascii=False)
            document.set_metadata(metadata)
            return document.tobytes(garbage=4, deflate=True)
    except (pymupdf.FileDataError, pymupdf.EmptyFileError) as exc:
        raise EquipmentEditError("Не удалось прочитать PDF") from exc


def _draw_equipment(page: pymupdf.Page, body: pymupdf.Rect, equipment: list[str]) -> None:
    """Размещает две колонки в карточке или сообщает о нехватке места.

    :param page: Страница документа PDF.
    :param body: Границы области оснащения на странице.
    :param equipment: Опции оснащения автомобиля.
    :raises EquipmentEditError: Невозможно изменить оснащение в документе.
    """
    values = equipment or ["Оснащение требует уточнения"]
    split = (len(values) + 1) // 2
    columns = [values[:split], values[split:]]
    width = body.width / 2
    font = pymupdf.Font(fontfile=str(FONT))
    for index, column in enumerate(columns):
        if not column:
            continue
        x = body.x0 + index * width
        y = body.y0
        for value in column:
            lines: list[str] = []
            current = ""
            for word in value.split():
                candidate = f"{current} {word}".strip()
                if font.text_length(candidate, fontsize=8) > width - 18:
                    if not current or font.text_length(word, fontsize=8) > width - 18:
                        raise EquipmentEditError("Слишком длинное слово в оснащении")
                    lines.append(current)
                    current = word
                else:
                    current = candidate
            if current:
                lines.append(current)
            height = len(lines) * 10 + 3
            if y + height > body.y1:
                raise EquipmentEditError("Оснащение не помещается в блок PDF. Сократите список.")
            page.draw_circle((x + 5, y + 5), 1.5, color=(0.86, 0.04, 0.09), width=0.7)
            page.insert_font(fontname="equipment", fontfile=str(FONT))
            for line in lines:
                page.insert_text((x + 11, y + 8), line, fontname="equipment", fontsize=8)
                y += 10
            y += 3


def read_equipment(content: bytes) -> tuple[list[str], str]:
    """Читает оснащение, не допуская одновременной работы PyMuPDF в потоках.

    :param content: Содержимое документа.
    :returns: Опции оснащения и версия для контроля изменений.
    """
    with PDF_LOCK:
        return _read_equipment(content)


def edit_equipment(content: bytes, equipment: list[str]) -> bytes:
    """Изменяет оснащение, последовательно выполняя операции PyMuPDF в процессе.

    :param content: Содержимое документа.
    :param equipment: Опции оснащения автомобиля.
    :returns: PDF с обновлённым оснащением.
    """
    with PDF_LOCK:
        return _edit_equipment(content, equipment)
