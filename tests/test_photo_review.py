import json
from dataclasses import replace
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from app.domain.photo_colors import photo_color_requirements
from app.domain.schemas import CarSearchFilters
from app.services.photo_review import (
    prepare_reviewed_photos,
    review_images,
    review_in_batches,
)
from app.services.photo_rules import (
    PhotoReview,
    parse_review_response,
    select_photo_indexes,
    verified_seat_color,
)
from PIL import Image


class SuitablePhotosReviewer:
    """Считает все переданные снимки подходящими для обложки."""

    async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
        """Возвращает уверенную оценку без надписей и областей для ретуши."""
        return json.dumps(
            {
                "photos": [
                    {
                        "index": i,
                        "cover": True,
                        "text_overlay": "none",
                        "cover_certain": True,
                        "uncertain": False,
                        "regions": [],
                    }
                    for i in range(len(images))
                ]
            },
        )


def test_open_trunk_is_not_cover_and_second_exterior_is_kept() -> None:
    """Открытый багажник не попадает на обложку, внешний вид остаётся в галерее."""
    photos = [
        {"index": 0, "cover": True, "cover_certain": True, "uncertain": False,
         "regions": [], "view": "front", "view_certain": True, "body_closed": False},
        {"index": 1, "cover": True, "cover_certain": True, "uncertain": False,
         "regions": [], "view": "front", "view_certain": True, "body_closed": True},
        {"index": 2, "cover": False, "cover_certain": True, "uncertain": False,
         "regions": [], "view": "exterior", "view_certain": True, "body_closed": True},
        {"index": 3, "cover": False, "cover_certain": True, "uncertain": False,
         "regions": [], "view": "dashboard", "view_certain": True, "body_closed": None},
    ]
    reviews = parse_review_response(json.dumps({"photos": photos}), len(photos))
    chosen = select_photo_indexes(list(range(len(photos))), reviews)
    assert chosen[:2] == [1, 2]


def test_seat_color_requires_agreeing_interior_views() -> None:
    """Проверяет обивку по салону и исключает конфликт и оценки кузова."""
    front = PhotoReview(
        cover=False,
        cover_certain=True,
        uncertain=False,
        regions=[],
        view="dashboard",
        view_certain=True,
        interior_color="beige",
    )
    rear = replace(front, view="rear_seats")
    exterior = replace(front, view="exterior", interior_color="black")
    assert verified_seat_color([front, exterior]) is None
    assert verified_seat_color([front, rear, exterior]) == "beige"
    assert verified_seat_color([front, rear, replace(rear, interior_color="red")]) is None


@pytest.mark.asyncio
async def test_excluded_seat_color_skips_photo_retouch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отклоняет красный салон по двум ракурсам до ретуши и подготовки галереи."""
    images = {"front": photo("red"), "rear": photo("darkred")}
    review = PhotoReview(
        cover=False,
        cover_certain=True,
        uncertain=False,
        regions=[],
        view="dashboard",
        view_certain=True,
        interior_color="red",
    )
    retouch = AsyncMock()
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls, *_: images[urls[0]])
    monkeypatch.setattr(
        "app.services.photo_review.review_in_batches",
        AsyncMock(return_value=[review, replace(review, view="rear_seats")]),
    )
    monkeypatch.setattr("app.services.photo_review.process_selected_photos", retouch)
    filters = CarSearchFilters(excluded_interior_colors=["red"])
    result = await prepare_reviewed_photos(
        ["front", "rear"], AsyncMock(), colors=photo_color_requirements(filters),
    )
    assert result == [] and result.verified_interior_color == "red"
    retouch.assert_not_called()


def photo(color: str) -> bytes:
    result = BytesIO()
    Image.new("RGB", (100, 100), color).save(result, "JPEG", quality=95)
    return result.getvalue()


def rgb_pixel(image: Image.Image, point: tuple[int, int]) -> tuple[int, ...]:
    """Проверяет, что в контрольной точке снимка доступны три канала цвета."""
    pixel = image.getpixel(point)
    assert isinstance(pixel, tuple) and len(pixel) == 3
    return pixel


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
async def test_review_rejects_bad_coordinates() -> None:
    class Reviewer:
        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": 0,
                            "cover": True,
                            "text_overlay": "none",
                            "cover_certain": True,
                            "uncertain": False,
                            "regions": [[0, 0, 1001, 200]],
                        }
                    ]
                }
            )

    with pytest.raises(ValueError):
        await review_images([photo("red")], Reviewer())


@pytest.mark.asyncio
async def test_review_ignores_overly_large_plate_region() -> None:
    class Reviewer:
        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": 0,
                            "cover": True,
                            "text_overlay": "none",
                            "cover_certain": True,
                            "uncertain": False,
                            "regions": [[100, 300, 900, 600]],
                        }
                    ]
                }
            )

    (result,) = await review_images([photo("red")], Reviewer())
    assert result.cover and result.uncertain and result.regions == []


@pytest.mark.asyncio
async def test_photo_batches_are_bounded_and_fail_independently() -> None:
    class Reviewer:
        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            assert len(images) <= 3
            if images[0] == b"0":
                raise TimeoutError
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": i,
                            "cover": i == 0,
                            "text_overlay": "none",
                            "cover_certain": True,
                            "uncertain": False,
                            "regions": [],
                        }
                        for i in range(len(images))
                    ]
                }
            )

    result = await review_in_batches([b"0", b"1", b"2", b"3"], Reviewer())
    assert len(result) == 4
    assert all(item.uncertain and not item.cover_certain for item in result[:3])
    assert result[3].cover and result[3].cover_certain


@pytest.mark.asyncio
async def test_stops_downloading_after_finding_cover_and_five_gallery_photos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested = []
    photos = [photo(c) for c in ("red", "green", "blue", "yellow", "white", "black")]

    def download(urls: list[str], *_: object) -> bytes:
        requested.append(urls[0])
        return photos[int(urls[0]) % len(photos)]

    monkeypatch.setattr("app.services.photo_review.proposal_photo", download)
    result = await prepare_reviewed_photos([str(i) for i in range(16)], SuitablePhotosReviewer())
    assert sorted(requested, key=int) == [str(i) for i in range(6)]
    assert result == photos


@pytest.mark.asyncio
async def test_selection_finds_required_views_beyond_first_six(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    colors = ["red", "green", "blue", "yellow", "white", "black", "purple", "orange", "pink"]
    photos = [photo(color) for color in colors]
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo", lambda urls, *_: photos[int(urls[0])]
    )
    labels = [
        "front",
        "other",
        "other",
        "other",
        "other",
        "other",
        "dashboard",
        "rear_seats",
        "door",
    ]

    class Reviewer:
        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            entries = []
            for i, image in enumerate(images):
                index = photos.index(image)
                entries.append(
                    {
                        "index": i,
                        "cover": index == 0,
                        "text_overlay": "none",
                        "cover_certain": True,
                        "view": labels[index],
                        "vehicle_photo": True,
                        "view_certain": True,
                        "uncertain": False,
                        "regions": [],
                    }
                )
            return json.dumps({"photos": entries})

    result = await prepare_reviewed_photos([str(i) for i in range(len(photos))], Reviewer())
    assert result[:5] == [photos[0], photos[1], photos[6], photos[7], photos[8]]
    assert len(set(result)) == len(result) == 6


@pytest.mark.asyncio
async def test_missing_views_use_available_photos_once(monkeypatch: pytest.MonkeyPatch) -> None:
    original = photo("red")
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls, *_: original)

    class Reviewer:
        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": i,
                            "cover": True,
                            "text_overlay": "none",
                            "cover_certain": True,
                            "view": "front",
                            "view_certain": True,
                            "uncertain": False,
                            "regions": [],
                        }
                        for i in range(len(images))
                    ]
                }
            )

    result = await prepare_reviewed_photos(["0"], Reviewer())
    assert result == [original]


@pytest.mark.asyncio
async def test_fills_missing_angles_with_unused_listing_photos(monkeypatch):
    photos = [photo(c) for c in ("red", "green", "blue", "yellow", "white", "black")]
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo", lambda urls, *_: photos[int(urls[0])]
    )

    class Reviewer:
        async def run(self, messages, images):
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": i,
                            "cover": image == photos[0],
                            "text_overlay": "none",
                            "cover_certain": True,
                            "view": "front" if image == photos[0] else "other",
                            "vehicle_photo": True,
                            "view_certain": True,
                            "uncertain": False,
                            "regions": [],
                        }
                        for i, image in enumerate(images)
                    ]
                }
            )

    assert await prepare_reviewed_photos([str(i) for i in range(6)], Reviewer()) == photos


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
    monkeypatch.setattr("app.services.photo_review.review_in_batches", review)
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
async def test_prefers_clearest_dashboard_when_multiple_views_available(monkeypatch):
    photos = [photo("red"), photo("green"), photo("blue")]
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo", lambda urls, *_: photos[int(urls[0])]
    )

    class Reviewer:
        async def run(self, messages, images):
            result = []
            for i, image in enumerate(images):
                index = photos.index(image)
                result.append(
                    {
                        "index": i,
                        "cover": index == 0,
                        "text_overlay": "none",
                        "cover_certain": True,
                        "view": "front" if index == 0 else "dashboard",
                        "view_certain": True,
                        "view_quality": [5, 2, 5][index],
                        "uncertain": False,
                        "regions": [],
                    }
                )
            return json.dumps({"photos": result})

    result = await prepare_reviewed_photos(["0", "1", "2"], Reviewer())
    assert result[2] == photos[2]


@pytest.mark.asyncio
async def test_front_view_can_be_used_as_cover_when_cover_flag_is_false(monkeypatch):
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
                            "view": "front",
                            "view_certain": True,
                            "uncertain": False,
                            "regions": [],
                        }
                    ]
                }
            )

    assert await prepare_reviewed_photos(["0"], Reviewer()) == [original]


@pytest.mark.asyncio
async def test_second_front_photo_replaces_cover_rejected_in_final_check(monkeypatch):
    photos = [photo("red"), photo("blue")]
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
                            "cover": True,
                            "cover_certain": True,
                            "view": "front",
                            "view_certain": True,
                            "uncertain": final and image == photos[0],
                            "regions": [],
                        }
                        for i, image in enumerate(images)
                    ]
                }
            )

    result = await prepare_reviewed_photos(["0", "1"], Reviewer())
    assert result[0] == photos[1]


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
        "app.services.photo_review.review_in_batches",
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


@pytest.mark.asyncio
@pytest.mark.parametrize("third_body, expected", [("чёрный", "black"), (None, None)])
async def test_photo_colors_need_agreement_and_do_not_use_invalid_values(
    monkeypatch,
    third_body,
    expected,
):
    photos = [photo(color) for color in ("black", "green", "white")]
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo", lambda urls, *_: photos[int(urls[0])]
    )
    observations = [("black", None), ("grey", "бежевый"), (third_body, ["unsupported"])]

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
                            "body_color": "red" if final else observations[photos.index(image)][0],
                            "interior_color": "red"
                            if final
                            else observations[photos.index(image)][1],
                        }
                        for i, image in enumerate(images)
                    ]
                }
            )

    result = await prepare_reviewed_photos(["0", "1", "2"], Reviewer())
    assert result == photos
    assert result.body_color == expected
    assert result.interior_color == "beige"


@pytest.mark.asyncio
async def test_exterior_becomes_cover_when_no_front_three_quarter_photo_is_available(monkeypatch):
    photos = [photo("blue"), photo("green")]
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo", lambda urls, *_: photos[int(urls[0])]
    )

    class Reviewer:
        async def run(self, messages, images):
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": i,
                            "cover": False,
                            "cover_certain": True,
                            "view": "exterior" if image == photos[1] else "dashboard",
                            "view_certain": True,
                            "uncertain": False,
                            "regions": [],
                        }
                        for i, image in enumerate(images)
                    ]
                }
            )

    assert await prepare_reviewed_photos(["0", "1"], Reviewer()) == [photos[1], None, photos[0]]
