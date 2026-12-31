"""Разбор наблюдений на фото и правила выбора снимков для КП."""

import json
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from math import ceil
from typing import cast

from pydantic import JsonValue

from app.domain.photo_colors import PaintFinish
from app.domain.taxonomy import COLORS, normalize_taxonomy
from app.services.photo.instructions import review_messages as review_messages

Point = tuple[int, int]
Region = tuple[int, int, int, int] | tuple[Point, Point, Point, Point]
TextPolygon = tuple[Point, ...]
VIEWS = {"front", "exterior", "dashboard", "rear_seats", "door", "other"}
OVERLAY_STATES = {"none", "prominent", "uncertain"}


@dataclass(frozen=True)
class PhotoReview:
    """Содержит разметку одной фотографии от модели.

    :ivar cover: Подходит ли снимок для обложки.
    :ivar cover_certain: Уверенно ли определена обложка.
    :ivar uncertain: Неопределённость оценки.
    :ivar regions: Области маскирования в шкале от 0 до 1000.
    :ivar view: Ракурс снимка.
    :ivar view_certain: Уверенно ли определён ракурс.
    :ivar categorized: Определена ли категория снимка.
    :ivar view_quality: Качество ракурса.
    :ivar text_overlay: Наложенный текст.
    :ivar review_failed: Признак ошибки проверки.
    :ivar text_regions: Контуры текста в шкале от 0 до 1000.
    :ivar text_unsafe: Небезопасный текст на снимке.
    :ivar drom_watermark_only: Только водяной знак Дрома.
    :ivar body_color: Цвет кузова.
    :ivar interior_color: Цвет салона.
    :ivar dealer_brand_visible: Виден ли бренд дилера.
    :ivar vehicle_photo: Изображён ли автомобиль.
    :ivar finish: Характер покрытия кузова.
    :ivar body_closed: Закрыты ли двери и крышки кузова.
    """

    cover: bool
    cover_certain: bool
    uncertain: bool
    regions: list[Region]
    view: str = "other"
    view_certain: bool = False
    categorized: bool = False
    view_quality: int = 3
    text_overlay: str = "uncertain"
    review_failed: bool = False
    text_regions: list[TextPolygon] = field(default_factory=list)
    text_unsafe: bool | None = None
    drom_watermark_only: bool = False
    body_color: str | None = None
    interior_color: str | None = None
    dealer_brand_visible: bool | None = None
    vehicle_photo: bool = True
    finish: PaintFinish = PaintFinish()
    body_closed: bool | None = None


def region_bounds(region: Region) -> tuple[int, int, int, int]:
    """Возвращает прямоугольник, ограничивающий область или полигон.

    :param region: Область изображения.
    :returns: Границы области в шкале от 0 до 1000 по каждой оси.
    """
    if isinstance(region[0], int):
        return region
    return (
        min(p[0] for p in region),
        min(p[1] for p in region),
        max(p[0] for p in region),
        max(p[1] for p in region),
    )


def parse_region(value: JsonValue) -> Region:
    """Принимает прямоугольник старого формата или выпуклый четырёхугольник.

    :param value: Значение из ответа модели по снимку.
    :returns: Область изображения.
    :raises ValueError: Неверные координаты или невыпуклый четырёхугольник.
    """
    if not isinstance(value, list) or len(value) != 4:
        raise ValueError("Invalid photo mask coordinates")
    if all(type(n) is int and 0 <= n <= 1000 for n in value):
        x1, y1, x2, y2 = cast(list[int], value)
        if x1 >= x2 or y1 >= y2:
            raise ValueError("Invalid photo mask coordinates")
        return (x1, y1, x2, y2)
    if not all(
        isinstance(p, list) and len(p) == 2 and all(type(n) is int and 0 <= n <= 1000 for n in p)
        for p in value
    ):
        raise ValueError("Invalid photo mask coordinates")
    points = tuple(tuple(p) for p in cast(list[list[int]], value))
    turns = []
    for i in range(4):
        a, b, c = points[i], points[(i + 1) % 4], points[(i + 2) % 4]
        turns.append((b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0]))
    if not (all(t > 0 for t in turns) or all(t < 0 for t in turns)):
        raise ValueError("Invalid plate polygon")
    return points  # type: ignore[return-value]


def parse_text_polygon(value: JsonValue) -> TextPolygon:
    """Проверяет полигон текстовой области в координатах 0..1000.

    :param value: Значение из ответа модели по снимку.
    :returns: Контур текста.
    :raises ValueError: Пустой многоугольник или недопустимые координаты.
    """
    if not isinstance(value, list) or not 3 <= len(value) <= 64:
        raise ValueError("Invalid text polygon")
    points = []
    for point in value:
        if (
            not isinstance(point, list)
            or len(point) != 2
            or not all(type(n) is int and 0 <= n <= 1000 for n in point)
        ):
            raise ValueError("Invalid text polygon coordinates")
        x, y = cast(list[int], point)
        points.append((x, y))
    area = sum(
        x1 * y2 - x2 * y1
        for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1], strict=True)
    )
    if area == 0:
        raise ValueError("Empty text polygon")
    return tuple(points)


def parse_photo_color(value: JsonValue) -> str | None:
    """Нормализует цвет фотографии или возвращает None.

    :param value: Значение из ответа модели по снимку.
    :returns: Распознанный цвет, если есть, иначе None.
    """
    canonical = normalize_taxonomy("color", value) if isinstance(value, str) else None
    return canonical if canonical in COLORS else None


def consensus_color(observations: Iterable[str | None]) -> str | None:
    """Выбирает цвет по строгому большинству наблюдений.

    :param observations: Наблюдения при проверке.
    :returns: Согласованный цвет, если есть, иначе None.
    """
    counts = Counter(color for color in observations if color is not None)
    if not counts:
        return None
    color, votes = counts.most_common(1)[0]
    return color if votes * 2 > counts.total() else None


def _verified_attribute(
    reviews: Iterable[PhotoReview],
    attribute: Callable[[PhotoReview], str | None],
    *,
    interior: bool = False,
) -> str | None:
    """Требует хотя бы два согласованных снимка нужной части машины.

    :param reviews: Результаты проверки снимков.
    :param attribute: Проверяемое свойство.
    :param interior: Относится ли проверка к салону.
    :returns: Подтверждённое свойство, если есть, иначе None.
    """
    views = {"dashboard", "rear_seats"} if interior else {"front", "exterior"}
    colors = [
        color
        for review in reviews
        if review.vehicle_photo
        and not review.review_failed
        and review.view_certain
        and review.view in views
        and review.view_quality >= 3
        and (color := attribute(review)) is not None
    ]
    return colors[0] if len(colors) >= 2 and len(set(colors)) == 1 else None


def verified_seat_color(reviews: Iterable[PhotoReview]) -> str | None:
    """Подтверждает обивку по фотографиям переднего и заднего рядов.

    :param reviews: Результаты проверки снимков.
    :returns: Подтверждённый цвет сидений, если есть, иначе None.
    """
    return _verified_attribute(reviews, lambda review: review.interior_color, interior=True)


def verified_body_color(reviews: Iterable[PhotoReview]) -> str | None:
    """Подтверждает окраску по внешним ракурсам автомобиля.

    :param reviews: Результаты проверки снимков.
    :returns: Подтверждённый цвет кузова, если есть, иначе None.
    """
    return _verified_attribute(reviews, lambda review: review.body_color)


def verified_finish(reviews: Sequence[PhotoReview], color: str | None) -> PaintFinish:
    """Подтверждает покрытие по согласованным наружным снимкам заданного цвета.

    :param reviews: Результаты проверки снимков.
    :param color: Цвет кузова.
    :returns: Подтверждённый тип покрытия.
    """
    matching = [r for r in reviews if color and r.body_color == color]
    return PaintFinish(
        _verified_attribute(matching, lambda review: review.finish.sheen),
        _verified_attribute(matching, lambda review: review.finish.effect),
    )


def parse_review_response(response: str, image_count: int) -> list[PhotoReview]:
    """Разбирает и валидирует ответ модели, сохраняя порядок фотографий.

    :param response: Ответ внешнего сервиса.
    :param image_count: Количество снимков.
    :returns: Оценки в порядке фотографий.
    :raises ValueError: Некорректная структура ответа или не все снимки получили оценку.
    """
    value = json.loads(response)
    if not isinstance(value, dict) or set(value) != {"photos"}:
        raise ValueError("Invalid image review response")
    entries = value["photos"]
    if not isinstance(entries, list) or len(entries) != image_count:
        raise ValueError("Image review does not cover every photo")
    result: dict[int, PhotoReview] = {}
    required = {"index", "cover", "cover_certain", "uncertain", "regions"}
    optional = {
        "vehicle_photo",
        "view",
        "view_certain",
        "view_quality",
        "text_overlay",
        "text_regions",
        "text_unsafe",
        "drom_watermark_only",
        "dealer_brand_visible",
        "body_color",
        "body_finish",
        "body_effect",
        "interior_color",
        "body_closed",
    }
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or not required <= entry.keys()
            or entry.keys() - required - optional
        ):
            raise ValueError("Invalid image review item")
        idx, regions = entry["index"], entry["regions"]
        categorized = "view" in entry and "view_certain" in entry
        view, view_certain = entry.get("view", "other"), entry.get("view_certain", False)
        # Старые ответы без классификации ракурсов сохраняют прежний порядок отбора.
        vehicle_photo = entry.get(
            "vehicle_photo",
            "view" not in entry or (view != "other" and view_certain),
        )
        view_quality = entry.get("view_quality", 3)
        text_overlay = entry.get("text_overlay", "uncertain")
        text_regions = entry.get("text_regions", [])
        text_unsafe = entry.get("text_unsafe")
        drom_watermark_only = entry.get("drom_watermark_only", False)
        dealer_brand_visible = entry.get("dealer_brand_visible")
        body_closed = entry.get("body_closed")
        if (
            type(idx) is not int
            or idx < 0
            or idx >= image_count
            or idx in result
            or type(entry["cover"]) is not bool
            or type(entry["cover_certain"]) is not bool
            or type(entry["uncertain"]) is not bool
            or type(vehicle_photo) is not bool
            or type(view_certain) is not bool
            or type(view_quality) is not int
            or not 1 <= view_quality <= 5
            or not isinstance(view, str)
            or view not in VIEWS
            or not isinstance(text_overlay, str)
            or text_overlay not in OVERLAY_STATES
            or ("text_unsafe" in entry and type(text_unsafe) is not bool)
            or type(drom_watermark_only) is not bool
            or ("dealer_brand_visible" in entry and type(dealer_brand_visible) is not bool)
            or (body_closed is not None and type(body_closed) is not bool)
            or not isinstance(text_regions, list)
            or len(text_regions) > 100
            or not isinstance(regions, list)
            or len(regions) > 100
        ):
            raise ValueError("Invalid image review values")
        valid: list[Region] = []
        uncertain = entry["uncertain"]
        for raw in regions:
            region = parse_region(raw)
            x1, y1, x2, y2 = region_bounds(region)
            if x2 - x1 > 350 or y2 - y1 > 160:
                uncertain = True
                continue
            valid.append(region)
        sheen = entry.get("body_finish")
        known_sheen = ("matte", "satin", "semi-matte", "semi_matte", "semimatte", "gloss")
        effect = entry.get("body_effect")
        result[idx] = PhotoReview(
            entry["cover"],
            entry["cover_certain"],
            uncertain,
            valid,
            view,
            view_certain,
            categorized,
            view_quality,
            text_overlay,
            text_regions=[parse_text_polygon(polygon) for polygon in text_regions],
            text_unsafe=text_unsafe,
            drom_watermark_only=drom_watermark_only,
            dealer_brand_visible=dealer_brand_visible,
            vehicle_photo=vehicle_photo,
            body_color=parse_photo_color(entry.get("body_color")),
            finish=PaintFinish(
                sheen if sheen in known_sheen else None,
                effect if effect in ("metallic", "pearl") else None,
            ),
            interior_color=parse_photo_color(entry.get("interior_color")),
            body_closed=body_closed,
        )
    return [result[i] for i in range(image_count)]


def covered_by_existing_mask(box: Region, previous: list[Region]) -> bool:
    """Не расширяет маску, если повторная проверка распознала её снова.

    :param box: Границы области снимка.
    :param previous: Предыдущая версия данных.
    :returns: True, если область уже закрыта маской.
    """
    bx1, by1, bx2, by2 = region_bounds(box)
    area = (bx2 - bx1) * (by2 - by1)
    for region in previous:
        x1, y1, x2, y2 = region_bounds(region)
        pad_x = max(4, ceil((x2 - x1) * 0.10))
        pad_y = max(4, ceil((y2 - y1) * 0.10))
        overlap_x = max(0, min(bx2, x2 + pad_x) - max(bx1, x1 - pad_x))
        overlap_y = max(0, min(by2, y2 + pad_y) - max(by1, y1 - pad_y))
        if area and overlap_x * overlap_y >= area * 0.8:
            return True
    return False


def select_cover(
    indexes: list[int],
    reviews: Sequence[PhotoReview] | Mapping[int, PhotoReview],
) -> int | None:
    """Выбирает достоверную обложку среди проверенных фотографий.

    :param indexes: Индексы выбранных элементов.
    :param reviews: Результаты проверки снимков.
    :returns: Индекс обложки, если есть, иначе None.
    """
    for i in indexes:
        if reviews[i].cover and reviews[i].cover_certain and reviews[i].body_closed is not False:
            return i
    for view in ("front", "exterior"):
        for i in indexes:
            if (
                reviews[i].view == view
                and reviews[i].view_certain
                and reviews[i].body_closed is not False
            ):
                return i
    return None


def select_photo_indexes(safe_indexes: list[int], reviews: list[PhotoReview]) -> list[int | None]:
    """Выбирает ракурсы и сохраняет место основной фотографии.

    :param safe_indexes: Индексы безопасных снимков.
    :param reviews: Результаты проверки снимков.
    :returns: Индексы снимков или None для незаполненных позиций.
    """
    cover = select_cover(safe_indexes, reviews)
    if any(reviews[i].categorized for i in safe_indexes):
        front = next(
            (
                i
                for i in safe_indexes
                if i != cover
                and reviews[i].view == "front"
                and reviews[i].view_certain
                and reviews[i].body_closed is not False
            ),
            None,
        )
        if front is None:
            front = next(
                (
                    i
                    for i in safe_indexes
                    if i != cover
                    and reviews[i].view == "exterior"
                    and reviews[i].view_certain
                    and reviews[i].body_closed is not False
                ),
                None,
            )
        chosen: list[int | None] = [cover, front]
        for view in ("dashboard", "rear_seats", "door"):
            candidates = [
                i
                for i in safe_indexes
                if reviews[i].view == view and reviews[i].view_certain and i not in chosen
            ]
            chosen.append(
                max(candidates, key=lambda i: (reviews[i].view_quality, -i)) if candidates else None
            )
        chosen.append(None)
    else:
        selected = [cover] + [i for i in safe_indexes if i != cover][:5]
        chosen = selected
    # Fill missing angles with unused photos from the same listing.
    chosen += [None] * (6 - len(chosen))
    for pos, index in enumerate(chosen):
        if index is None and pos > 0:
            chosen[pos] = next((i for i in safe_indexes if i not in chosen), None)
    while chosen and chosen[-1] is None:
        chosen.pop()
    return chosen
