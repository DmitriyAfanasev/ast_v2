"""Reverse Drom's translucent photo overlay while preserving the original detail."""

from functools import cache
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import cv2
import numpy as np
from PIL import Image

REFERENCE_WIDTH = 600
MIN_MATCH = 0.06
OPACITY = 0.08


@cache
def watermark_templates() -> tuple[np.ndarray, ...]:
    # Both outlines were measured from aligned 600px and 1200px public Drom photos.
    """Возвращает шаблоны логотипа Дром для поиска на фото.

    :returns: Шаблоны для поиска водяного знака.
    """
    directory = Path(__file__).with_name("assets")
    masks = []
    for name in ("drom-classic.png", "drom-modern.png"):
        with Image.open(directory / name) as mask:
            masks.append(np.asarray(mask, dtype=np.float32) / 255)
    return tuple(masks)


def high_pass(image: np.ndarray) -> np.ndarray:
    """Выделяет мелкие детали изображения для сопоставления.

    :param image: Обрабатываемый снимок.
    :returns: Изображение после высокочастотной фильтрации.
    """
    detail = image - cv2.GaussianBlur(image, (0, 0), 7)
    return cv2.GaussianBlur(detail, (0, 0), 1.25)


def remove_drom_watermark(url: str, content: bytes) -> bytes:
    """Удаляет полупрозрачный водяной знак Дром с фотографии.

    :param url: Адрес ресурса.
    :param content: Содержимое документа.
    :returns: Содержимое обработанного изображения.
    """
    parts = urlsplit(url)
    host = parts.hostname or ""
    if not host.endswith(".auto.drom.ru") or not parts.path.startswith("/photo/"):
        return content
    with Image.open(BytesIO(content)) as source:
        image = np.array(source.convert("RGB"))
    height, width = image.shape[:2]
    normalized_height = round(height * REFERENCE_WIDTH / width)
    if normalized_height < 220:
        return content
    gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
    gray = cv2.resize(gray, (REFERENCE_WIDTH, normalized_height), interpolation=cv2.INTER_AREA)
    # A white alpha overlay adds a fixed signal in this color space.
    detail = high_pass(-np.log(np.maximum(255.0 - gray.astype(np.float32), 20) / 255))

    match = None
    best_score = MIN_MATCH
    for mask in watermark_templates():
        mask_height, mask_width = mask.shape
        # At this reference width the mark sits about two thirds down either orientation.
        left = (REFERENCE_WIDTH - mask_width) // 2 - 3
        top = max(0, 490 + round((normalized_height - 800) * 0.67) - 5)
        right = left + mask_width + 6
        bottom = min(normalized_height, top + mask_height + 10)
        if bottom - top < mask_height:
            continue
        scores = cv2.matchTemplate(
            detail[top:bottom, left:right],
            high_pass(mask),
            cv2.TM_CCOEFF_NORMED,
        )
        scores = np.subtract(
            scores,
            (
                np.abs(np.arange(scores.shape[1]) - 3)[None, :]
                + np.abs(np.arange(scores.shape[0]) - 5)[:, None]
            )
            * 0.004,
            dtype=np.float32,
        )
        _, score, _, (dx, dy) = cv2.minMaxLoc(scores)
        if score > best_score:
            best_score = score
            match = (mask, left + dx, top + dy)
    if match is None:
        return content

    mask, left, top = match
    mask_height, mask_width = mask.shape
    scale = width / REFERENCE_WIDTH
    x0, x1 = round(left * scale), round((left + mask_width) * scale)
    y0, y1 = round(top * scale), min(height, round((top + mask_height) * scale))
    alpha = cv2.resize(mask, (x1 - x0, y1 - y0), interpolation=cv2.INTER_LINEAR)
    alpha = cv2.GaussianBlur(alpha, (0, 0), max(0.5, 0.45 * scale))[..., None] * OPACITY
    patch = image[y0:y1, x0:x1]
    restored = (patch.astype(np.float32) - alpha * 255) / (1 - alpha)
    patch[:] = np.rint(restored).clip(0, 255).astype(np.uint8)
    buffer = BytesIO()
    Image.fromarray(image).save(buffer, "JPEG", quality=92)
    return buffer.getvalue()
