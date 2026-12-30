import json
from dataclasses import replace
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from app.services.photo_review import (
    prepare_reviewed_photos,
)
from app.services.photo_rules import (
    PhotoReview,
)
from PIL import Image
from support.photos import photo, rgb_pixel
from support.reviewer import SuitablePhotosReviewer


@pytest.mark.asyncio
async def test_first_suitable_cover_and_redacted_gallery(monkeypatch: pytest.MonkeyPatch) -> None:
    photos = [photo("red"), photo("green"), photo("blue")]
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo", lambda urls, *_: photos[int(urls[0])]
    )

    class Reviewer:
        calls = 0

        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            self.calls += 1
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": i,
                            "cover": i == 1,
                            "text_overlay": "none",
                            "cover_certain": True,
                            "uncertain": False,
                            "regions": [[400, 430, 600, 570]] if self.calls == 1 and i == 1 else [],
                        }
                        for i in range(len(images))
                    ]
                }
            )

    reviewer = Reviewer()
    result = await prepare_reviewed_photos(["0", "1", "2"], reviewer)
    assert reviewer.calls == 2
    assert result[1:] == [photos[0], photos[2]]
    with Image.open(BytesIO(result[0] or b"")) as image:
        assert all(value < 45 for value in rgb_pixel(image, (50, 50)))
        assert rgb_pixel(image, (5, 5))[1] > 80


@pytest.mark.asyncio
async def test_first_listing_image_has_priority_when_suitable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    photos = [photo("red"), photo("blue")]
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo", lambda urls, *_: photos[int(urls[0])]
    )

    assert await prepare_reviewed_photos(["0", "1"], SuitablePhotosReviewer()) == photos


@pytest.mark.asyncio
async def test_uncertain_cover_is_not_used_when_later_photo_is_suitable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    photos = [photo("red"), photo("blue")]
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo", lambda urls, *_: photos[int(urls[0])]
    )

    class Reviewer:
        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": i,
                            "cover": True,
                            "text_overlay": "none",
                            "cover_certain": i != 0,
                            "uncertain": False,
                            "regions": [],
                        }
                        for i in range(len(images))
                    ]
                }
            )

    assert await prepare_reviewed_photos(["0", "1"], Reviewer()) == [photos[1], photos[0]]


@pytest.mark.asyncio
async def test_review_failure_does_not_use_unchecked_photo(monkeypatch: pytest.MonkeyPatch) -> None:
    original = photo("red")
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls, *_: original)

    class Reviewer:
        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            raise RuntimeError("unavailable")

    assert await prepare_reviewed_photos(["0"], Reviewer()) == []


@pytest.mark.asyncio
async def test_ad_is_not_a_cover_or_a_spare_photo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Запрет рекламы важнее ракурса, её цвет и надписи не участвуют в подготовке КП."""
    ad, car = photo("yellow"), photo("red")
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo",
        lambda urls, *_: ad if urls[0] == "ad" else car,
    )
    front = PhotoReview(
        cover=True,
        cover_certain=True,
        uncertain=False,
        regions=[],
        view="front",
        view_certain=True,
        categorized=True,
        body_color="red",
    )
    poster = replace(front, vehicle_photo=False, body_color="yellow", dealer_brand_visible=True)
    review = AsyncMock(side_effect=[[poster, front], [front]])
    monkeypatch.setattr("app.services.photo.inspection.review_in_batches", review)
    client = AsyncMock()
    client.edit_image = AsyncMock()
    result = await prepare_reviewed_photos(["ad", "car"], client)
    assert result == [car]
    assert result.body_color == "red"
    assert result.diagnostics["confirmed_cover_candidates"] == 1
    client.edit_image.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected_at", ["initial", "final", "unconfirmed"])
async def test_gallery_replaces_video_thumbnail_with_vehicle_photo(
    monkeypatch: pytest.MonkeyPatch,
    rejected_at: str,
) -> None:
    """Вместо второго слайда с рекламой берёт деталь из следующей партии."""
    photos = [photo(c) for c in ("red", "green", "blue", "yellow", "white", "black", "purple")]
    views = ["front", "other", "front", "dashboard", "rear_seats", "door", "other"]
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo",
        lambda urls, *_: photos[int(urls[0])],
    )

    checked: set[bytes] = set()

    class Reviewer:
        """Различает подтверждённую деталь и рекламную заставку без значка плеера."""

        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            """Имитирует обнаружение рекламы на указанном этапе проверки."""
            repeated = all(image in checked for image in images)
            checked.update(images)
            stage = "final" if repeated else "initial"
            entries = []
            for index, image in enumerate(images):
                position = photos.index(image)
                entry = {
                    "index": index,
                    "cover": position == 0,
                    "cover_certain": True,
                    "view": views[position],
                    "view_certain": True,
                    "uncertain": False,
                    "regions": [],
                }
                if position != 1 or rejected_at != "unconfirmed":
                    entry["vehicle_photo"] = position != 1 or stage != rejected_at
                entries.append(entry)
            return json.dumps({"photos": entries})

    result = await prepare_reviewed_photos([str(i) for i in range(len(photos))], Reviewer())
    assert result == [photos[0], *photos[2:]]


@pytest.mark.asyncio
async def test_gallery_excludes_dealer_signs_found_by_final_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Отклоняет снимки с вывеской, даже если без них галерея станет короче."""
    photos = [photo(c) for c in ("red", "green", "blue")]
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo", lambda urls, *_: photos[int(urls[0])]
    )

    checked: set[bytes] = set()

    class Reviewer:
        async def run(self, messages, images):
            final = all(image in checked for image in images)
            checked.update(images)
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": i,
                            "cover": image == photos[0],
                            "cover_certain": True,
                            "uncertain": False,
                            "regions": [],
                            "text_unsafe": final and image != photos[0],
                            "dealer_brand_visible": final and image != photos[0],
                        }
                        for i, image in enumerate(images)
                    ]
                }
            )

    assert await prepare_reviewed_photos(["0", "1", "2"], Reviewer()) == [photos[0]]


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", [0, None, False, 1])
async def test_gallery_cover_requires_explicit_exterior_choice(
    monkeypatch: pytest.MonkeyPatch,
    selection: int | bool | None,
) -> None:
    """Проверяет выбор из очищенной галереи без салона, отклонённых кадров и дублей."""
    photos = [photo(color) for color in ("red", "green", "blue")]
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo", lambda urls, *_: photos[int(urls[0])]
    )
    other = PhotoReview(False, True, False, [], categorized=True, view_certain=True)
    dashboard = replace(other, view="dashboard")
    cover = replace(other, cover=True, view="front")
    monkeypatch.setattr(
        "app.services.photo.inspection.review_in_batches",
        AsyncMock(
            side_effect=[
                [other, cover, dashboard],
                [replace(cover, uncertain=True), other, dashboard],
            ]
        ),
    )
    client = AsyncMock()
    client.run.return_value = json.dumps({"index": selection})
    result = await prepare_reviewed_photos(["0", "1", "2"], client)
    assert client.run.await_args.args[1] == [photos[0]]
    assert result[0] == (photos[0] if type(selection) is int and selection == 0 else None)
    assert result.count(photos[0]) == 1
    assert photos[1] not in result and photos[2] in result


@pytest.mark.asyncio
async def test_no_diagonal_cover_keeps_interior_in_gallery(monkeypatch):
    original = photo("red")
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls, *_: original)

    class Reviewer:
        async def run(self, messages, images):
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": 0,
                            "cover": False,
                            "cover_certain": True,
                            "view": "dashboard",
                            "view_certain": True,
                            "uncertain": False,
                            "regions": [],
                        }
                    ]
                }
            )

    result = await prepare_reviewed_photos(["0"], Reviewer())
    assert result[0] is None
    assert [image for image in result if image is not None] == [original]
