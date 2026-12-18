import json
from dataclasses import replace
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from app.documents.drom_watermark import remove_drom_watermark, watermark_templates
from app.services.photo_review import (
    PhotoReview,
    Region,
    covered_by_existing_mask,
    mask_photo,
    prepare_reviewed_photos,
    review_images,
    review_in_batches,
    verified_seat_color,
)
from PIL import Image, ImageDraw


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
    result = await prepare_reviewed_photos(
        ["front", "rear"], AsyncMock(), excluded_interior_colors=["red"]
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
                            "uncertain": False,
                            "regions": [],
                        }
                        for i in range(len(images))
                    ]
                }
            )

    assert await prepare_reviewed_photos(["0", "1"], Reviewer()) == photos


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
            assert "Never mask the car manufacturer's emblem" in messages[0]["content"]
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
                            "uncertain": False,
                            "regions": [],
                        }
                        for i in range(len(images))
                    ]
                }
            )

    monkeypatch.setattr("app.services.photo_review.proposal_photo", download)
    result = await prepare_reviewed_photos([str(i) for i in range(16)], Reviewer())
    assert sorted(requested, key=int) == [str(i) for i in range(6)]
    assert result == photos


def test_mask_is_opaque_and_keeps_unrelated_pixels() -> None:
    original = photo("white")
    masked = mask_photo(original, [(400, 400, 600, 600)])
    with Image.open(BytesIO(masked)) as image:
        assert max(rgb_pixel(image, (50, 50))) < 40
        assert min(rgb_pixel(image, (5, 5))) > 240


def test_second_pass_skips_existing_mask_but_keeps_new_region() -> None:
    original: list[Region] = [(400, 400, 600, 500)]
    assert covered_by_existing_mask((410, 410, 590, 490), original)
    assert not covered_by_existing_mask((700, 100, 800, 200), original)


def test_mask_follows_perspective_instead_of_covering_bounding_box() -> None:
    original = photo("white")
    polygon = ((300, 300), (700, 400), (700, 500), (300, 400))
    masked = mask_photo(original, [polygon])
    with Image.open(BytesIO(masked)) as image:
        assert max(rgb_pixel(image, (50, 40))) < 45
        assert min(rgb_pixel(image, (65, 32))) > 230
        assert min(rgb_pixel(image, (35, 48))) > 230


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

    class Reviewer:
        """Различает подтверждённую деталь и рекламную заставку без значка плеера."""

        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            """Имитирует обнаружение рекламы на указанном этапе проверки."""
            stage = "final" if "final check" in messages[1]["content"] else "initial"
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

    class Reviewer:
        async def run(self, messages, images):
            final = "final check" in messages[1]["content"]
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
async def test_keeps_photos_with_unrelated_text_outside_plates(monkeypatch):
    photos = [photo("red"), photo("blue"), photo("green")]
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo", lambda urls, *_: photos[int(urls[0])]
    )

    class Reviewer:
        async def run(self, messages, images):
            assert "Leave unrelated dates, native car markings" in messages[0]["content"]
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": i,
                            "cover": image in (photos[0], photos[1]),
                            "cover_certain": True,
                            "uncertain": False,
                            "text_overlay": "prominent" if image == photos[0] else "none",
                            "regions": [],
                        }
                        for i, image in enumerate(images)
                    ]
                }
            )

    result = await prepare_reviewed_photos(["0", "1", "2"], Reviewer())
    assert result == photos


@pytest.mark.asyncio
async def test_retouches_showroom_sign_and_checks_photo_again(monkeypatch):
    wall = (120, 80, 50)
    car = (25, 30, 35)
    image = Image.new("RGB", (200, 200), wall)
    draw = ImageDraw.Draw(image)
    draw.rectangle((30, 60, 42, 99), fill="yellow")
    draw.rectangle((20, 100, 185, 165), fill=car)
    content = BytesIO()
    image.save(content, "PNG")
    original = content.getvalue()
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls, *_: original)

    class Reviewer:
        calls = 0

        async def run(self, messages, images):
            self.calls += 1
            text = []
            if self.calls == 1:
                assert images == [original]
                assert "physical showroom signs" in messages[0]["content"]
                text = [[[145, 295], [215, 295], [215, 498], [145, 498]]]
            else:
                assert "final check" in messages[1]["content"]
                with Image.open(BytesIO(images[0])) as edited:
                    assert edited.getpixel((36, 76)) == pytest.approx(wall, abs=10)
                    assert edited.getpixel((100, 130)) == pytest.approx(car, abs=5)
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": 0,
                            "cover": True,
                            "cover_certain": True,
                            "uncertain": False,
                            "regions": [],
                            "text_regions": text,
                            "text_unsafe": False,
                            "dealer_brand_visible": bool(text),
                        }
                    ]
                }
            )

    reviewer = Reviewer()
    (result,) = await prepare_reviewed_photos(["0"], reviewer)
    assert reviewer.calls == 2
    assert result is not None and result != original


@pytest.mark.asyncio
async def test_photo_with_large_dealer_sign_is_excluded_when_retouch_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Исключает обложку, если маска вывески больше безопасного размера."""
    original = photo("red")
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls, *_: original)
    review = AsyncMock(
        return_value=json.dumps(
            {
                "photos": [
                    {
                        "index": 0,
                        "cover": True,
                        "cover_certain": True,
                        "uncertain": False,
                        "regions": [],
                        "text_unsafe": False,
                        "dealer_brand_visible": True,
                        "text_regions": [[[100, 100], [900, 100], [900, 400], [100, 400]]],
                    }
                ],
            }
        )
    )
    client = AsyncMock()
    client.run = review
    assert await prepare_reviewed_photos(["0"], client) == [None]
    review.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "same_vehicle",
        "remaining_brand",
        "has_safe_regions",
        "local_residual",
        "agent_residual",
        "initial_cover",
        "accepted",
    ),
    [
        (True, False, True, False, False, True, True),
        (True, False, True, True, False, True, True),
        (False, False, False, False, False, True, False),
        (True, True, False, False, False, True, False),
        (True, False, True, False, True, True, True),
        (True, False, True, False, False, False, True),
        (True, True, False, False, False, False, False),
    ],
)
async def test_agent_retouch_requires_vehicle_and_branding_checks(
    monkeypatch: pytest.MonkeyPatch,
    same_vehicle: bool,
    remaining_brand: bool,
    has_safe_regions: bool,
    local_residual: bool,
    agent_residual: bool,
    initial_cover: bool,
    accepted: bool,
) -> None:
    """Использует результат агента только после сверки автомобиля и проверки надписи."""
    original, edited = photo("red"), photo("green")
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls, *_: original)

    class Editor:
        """Имитирует встроенный редактор и независимый просмотр результата."""

        calls = 0
        edited_checks = 0

        async def edit_image(self, prompt: str, image: bytes) -> bytes:
            """Возвращает только тестовый результат ретуши."""
            assert image == original and "preserve" in prompt.casefold()
            self.calls += 1
            return edited

        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            """Возвращает результат проверки кадра или сравнения двух версий."""
            if len(images) == 2:
                assert images[0] == original and images[1] != original
                if has_safe_regions:
                    with Image.open(BytesIO(images[1])) as blended:
                        assert blended.getpixel((10, 10)) == pytest.approx((254, 0, 0), abs=3)
                        assert blended.getpixel((50, 50)) == pytest.approx((0, 128, 1), abs=3)
                return json.dumps({"vehicle_unchanged": same_vehicle, "same_framing": True})
            final = "final check" in messages[1]["content"]
            if final and self.calls:
                self.edited_checks += 1
            small_residue = agent_residual and final and self.edited_checks == 1
            unremoved = remaining_brand or small_residue or (local_residual and not self.calls)
            regions = (
                [[[400, 400], [600, 400], [600, 600], [400, 600]]]
                if has_safe_regions and not final
                else []
            )
            if small_residue:
                regions = [[[650, 200], [680, 200], [680, 260], [650, 260]]]
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": 0,
                            "cover": final or initial_cover,
                            "cover_certain": final or initial_cover,
                            "uncertain": False,
                            "regions": [],
                            "text_unsafe": not final and not local_residual,
                            "dealer_brand_visible": unremoved if final else True,
                            "text_regions": regions,
                        }
                    ]
                }
            )

    editor = Editor()
    result = await prepare_reviewed_photos(["0"], editor)
    assert editor.calls == 1
    assert editor.edited_checks == (2 if agent_residual else 1)
    assert bool(result[0]) is accepted
    if accepted:
        assert result[0] != original


@pytest.mark.asyncio
@pytest.mark.parametrize("text_unsafe", [False, True])
async def test_replaces_cover_with_unremoved_text_from_next_batch(monkeypatch, text_unsafe):
    photos = [photo(c) for c in ("red", "green", "blue", "yellow", "white", "black", "purple")]
    requested = []

    def download(urls: list[str], *_: object) -> bytes:
        requested.append(urls[0])
        return photos[int(urls[0])]

    monkeypatch.setattr("app.services.photo_review.proposal_photo", download)
    text = [[[50, 50], [450, 50], [450, 120], [50, 120]]]

    class Reviewer:
        async def run(self, messages, images):
            final = "final check" in messages[1]["content"]
            entries = []
            for i, image in enumerate(images):
                has_text = image == photos[0] or (final and image not in photos)
                entries.append(
                    {
                        "index": i,
                        "cover": image in (photos[0], photos[6]),
                        "cover_certain": True,
                        "uncertain": False,
                        "regions": [],
                        "text_unsafe": text_unsafe and has_text,
                        "text_regions": text if has_text and not text_unsafe else [],
                    }
                )
            return json.dumps({"photos": entries})

    result = await prepare_reviewed_photos([str(i) for i in range(len(photos))], Reviewer())
    assert sorted(requested, key=int) == [str(i) for i in range(len(photos))]
    assert result == [photos[6], *photos[1:6]]


@pytest.mark.asyncio
async def test_missing_overlay_classification_does_not_discard_photo(monkeypatch):
    original = photo("red")
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls, *_: original)

    class Reviewer:
        async def run(self, messages, images):
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": 0,
                            "cover": True,
                            "cover_certain": True,
                            "uncertain": False,
                            "regions": [],
                        }
                    ]
                }
            )

    assert await prepare_reviewed_photos(["0"], Reviewer()) == [original]


@pytest.mark.asyncio
async def test_final_plate_uncertainty_rejects_previously_selected_photo(monkeypatch):
    original = photo("red")
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls, *_: original)

    class Reviewer:
        calls = 0

        async def run(self, messages, images):
            self.calls += 1
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": 0,
                            "cover": True,
                            "cover_certain": True,
                            "uncertain": self.calls > 1,
                            "regions": [],
                        }
                    ]
                }
            )

    assert await prepare_reviewed_photos(["0"], Reviewer()) == [None]


@pytest.mark.asyncio
async def test_searches_beyond_first_batch_when_plate_checks_are_uncertain(monkeypatch):
    photos = [
        photo(color) for color in ("red", "green", "blue", "yellow", "white", "black", "purple")
    ]
    seen = []

    def download(urls: list[str], *_: object) -> bytes:
        seen.append(urls[0])
        return photos[int(urls[0])]

    monkeypatch.setattr("app.services.photo_review.proposal_photo", download)

    class Reviewer:
        async def run(self, messages, images):
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": index,
                            "cover": True,
                            "cover_certain": True,
                            "uncertain": image != photos[6],
                            "regions": [],
                        }
                        for index, image in enumerate(images)
                    ]
                }
            )

    assert await prepare_reviewed_photos([str(i) for i in range(7)], Reviewer()) == [photos[6]]
    assert sorted(seen, key=int) == [str(i) for i in range(7)]


@pytest.mark.asyncio
async def test_unavailable_second_check_keeps_initially_verified_photo(monkeypatch):
    original = photo("red")
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls, *_: original)

    class Reviewer:
        calls = 0

        async def run(self, messages, images):
            self.calls += 1
            if self.calls > 1:
                raise TimeoutError("review unavailable")
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": 0,
                            "cover": True,
                            "cover_certain": True,
                            "uncertain": False,
                            "text_overlay": "none",
                            "regions": [],
                        }
                    ]
                }
            )

    assert await prepare_reviewed_photos(["0"], Reviewer()) == [original]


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

    class Reviewer:
        async def run(self, messages, images):
            final = "This is the final check." in messages[1]["content"]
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

    class Reviewer:
        async def run(self, messages, images):
            final = "final check" in messages[1]["content"]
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


@pytest.mark.asyncio
@pytest.mark.parametrize("dealer_brand", [False, True])
async def test_watermark_backup_requires_no_dealer_branding(
    monkeypatch: pytest.MonkeyPatch,
    dealer_brand: bool,
) -> None:
    """Оставляет водяной знак в резерве только при отсутствии вывески дилера."""
    original = photo("red")
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls, *_: original)

    class Reviewer:
        async def run(self, messages, images):
            final = "final check" in messages[1]["content"]
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": 0,
                            "cover": True,
                            "cover_certain": True,
                            "uncertain": False,
                            "regions": [] if final else [[450, 480, 550, 520]],
                            "text_unsafe": True,
                            "drom_watermark_only": True,
                            "dealer_brand_visible": final and dealer_brand,
                        }
                    ]
                }
            )

    (cover,) = await prepare_reviewed_photos(["0"], Reviewer())
    if dealer_brand:
        assert cover is None
        return
    with Image.open(BytesIO(cover or b"")) as image:
        assert max(rgb_pixel(image, (50, 50))) < 45
        assert rgb_pixel(image, (5, 5))[0] > 200


@pytest.mark.parametrize("variant", [0, 1])
def test_drom_overlay_is_removed_without_redrawing_background(variant):
    color = (54, 75, 96)
    original = Image.new("RGB", (600, 800), color)
    mask = Image.fromarray((watermark_templates()[variant] * 255).astype("uint8"))
    overlay = Image.new("L", original.size)
    overlay.paste(mask.point(lambda value: round(value * 0.08)), (145, 490))
    watermarked = Image.composite(Image.new("RGB", original.size, "white"), original, overlay)
    buffer = BytesIO()
    watermarked.save(buffer, "PNG")
    content = buffer.getvalue()
    url = "https://s31.auto.drom.ru/photo/one/gen1200.jpg"

    retouched = remove_drom_watermark(url, content)
    assert retouched != content
    assert remove_drom_watermark("https://example.com/photo/a.jpg", content) == content
    clean = BytesIO()
    original.save(clean, "PNG")
    assert remove_drom_watermark(url, clean.getvalue()) == clean.getvalue()
    with Image.open(BytesIO(retouched)) as edited:
        inside_mask = next(
            (x + 145, y + 490)
            for y in range(2, mask.height - 2)
            for x in range(2, mask.width - 2)
            if mask.crop((x - 2, y - 2, x + 3, y + 3)).getextrema()[0] == 255
        )
        assert edited.getpixel(inside_mask) == pytest.approx(color, abs=5)
        assert edited.getpixel((30, 30)) == pytest.approx(color, abs=3)
