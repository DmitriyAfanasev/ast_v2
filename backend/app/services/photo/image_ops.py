"""Чистые операции локальной маскировки и сохранения фотографий."""

from io import BytesIO
from math import ceil, floor

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from app.services.photo_rules import Region, TextPolygon, region_bounds


def mask_photo(
    content: bytes,
    regions: list[Region],
    *,
    text_regions: list[TextPolygon] | None = None,
) -> bytes:
    """Локально восстанавливает фон под надписями и закрывает таблички.

    :param content: Содержимое документа.
    :param regions: Области для маскирования.
    :param text_regions: Многоугольники с текстом на снимке.
    :returns: Содержимое обработанного изображения.
    :raises ValueError: Маска ретуши закрывает слишком большую часть снимка.
    """
    if not regions and not text_regions:
        return content
    with Image.open(BytesIO(content), formats=["JPEG", "PNG", "WEBP"]) as source:
        image = source.convert("RGB")
    width, height = image.size
    if text_regions:
        mask = Image.new("L", image.size)
        draw_mask = ImageDraw.Draw(mask)
        for polygon in text_regions:
            points = [
                (round(x * (width - 1) / 1000), round(y * (height - 1) / 1000)) for x, y in polygon
            ]
            draw_mask.polygon(points, fill=255)
        mask_pixels = np.asarray(mask)
        if np.count_nonzero(mask_pixels) > width * height * 0.08:
            raise ValueError("Text retouching mask covers too much of the photo")
        image = Image.fromarray(cv2.inpaint(np.asarray(image), mask_pixels, 3, cv2.INPAINT_TELEA))
    draw = ImageDraw.Draw(image)
    for region in regions:
        if isinstance(region[0], int):
            x1, y1, x2, y2 = region_bounds(region)
            pad_x = max(3, ceil((x2 - x1) * width / 1000 * 0.10))
            pad_y = max(3, ceil((y2 - y1) * height / 1000 * 0.10))
            draw.rectangle(
                (
                    max(0, floor(x1 * width / 1000) - pad_x),
                    max(0, floor(y1 * height / 1000) - pad_y),
                    min(width - 1, ceil(x2 * width / 1000) + pad_x),
                    min(height - 1, ceil(y2 * height / 1000) + pad_y),
                ),
                fill=(24, 24, 24),
            )
        else:
            points = [
                (round(x * (width - 1) / 1000), round(y * (height - 1) / 1000)) for x, y in region
            ]
            draw.polygon(points, fill=(24, 24, 24))
            draw.line(points + [points[0]], fill=(24, 24, 24), width=2)
    result = BytesIO()
    image.save(result, "JPEG", quality=92)
    return result.getvalue()


def normalize_editor_image(
    original: bytes,
    edited: bytes,
    text_regions: list[TextPolygon],
) -> bytes:
    """Переносит отредактированный фон в отмеченные зоны и сохраняет остальной кадр.

    :param original: Исходные данные до преобразования.
    :param edited: Результат редактирования.
    :param text_regions: Многоугольники с текстом на снимке.
    :returns: Содержимое обработанного изображения.
    :raises ValueError: Недопустимые размеры или слишком большая область правки фона.
    """
    with (
        Image.open(BytesIO(original)) as source,
        Image.open(
            BytesIO(edited),
            formats=["PNG", "JPEG", "WEBP"],
        ) as result,
    ):
        if (
            max(result.size) > 4096
            or getattr(result, "n_frames", 1) != 1
            or abs(result.width * source.height / (result.height * source.width) - 1) > 0.03
        ):
            raise ValueError("Invalid edited photo dimensions")
        resized = result.convert("RGB")
        if text_regions:
            mask = Image.new("L", source.size)
            draw = ImageDraw.Draw(mask)
            for polygon in text_regions:
                coordinates = [
                    (round(x * (source.width - 1) / 1000), round(y * (source.height - 1) / 1000))
                    for x, y in polygon
                ]
                draw.polygon(coordinates, fill=255)
            padding = min(12, max(1, round(min(source.size) * 0.01)))
            mask = mask.filter(ImageFilter.MaxFilter(2 * padding + 1))
            mask = mask.filter(ImageFilter.GaussianBlur(radius=padding / 3))
            if sum(mask.histogram()[1:]) > source.width * source.height * 0.35:
                raise ValueError("Edited background area is too large")
            resized = Image.composite(
                resized.resize(source.size, Image.Resampling.LANCZOS),
                source.convert("RGB"),
                mask,
            )
        resized.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
        output = BytesIO()
        resized.save(output, "JPEG", quality=94)
        return output.getvalue()
