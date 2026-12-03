import json
from io import BytesIO

import pytest
from app.services.photo_review import (
    covered_by_existing_mask,
    mask_photo,
    prepare_reviewed_photos,
    review_images,
    review_in_batches,
)
from PIL import Image


def photo(color: str) -> bytes:
    result = BytesIO()
    Image.new("RGB", (100, 100), color).save(result, "JPEG", quality=95)
    return result.getvalue()


@pytest.mark.asyncio
async def test_first_suitable_cover_and_redacted_gallery(monkeypatch: pytest.MonkeyPatch) -> None:
    photos = [photo("red"), photo("green"), photo("blue")]
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls: photos[int(urls[0])])

    class Reviewer:
        calls = 0

        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            self.calls += 1
            return json.dumps({"photos": [{
                "index": i, "cover": i == 1, "text_overlay": "none", "cover_certain": True, "uncertain": False,
                "regions": [[400, 430, 600, 570]] if self.calls == 1 and i == 1 else [],
            } for i in range(len(images))]})

    reviewer = Reviewer()
    result = await prepare_reviewed_photos(["0", "1", "2"], reviewer)
    assert reviewer.calls == 2
    assert result[1:] == [photos[0], photos[2]]
    with Image.open(BytesIO(result[0] or b"")) as image:
        assert all(value < 45 for value in image.getpixel((50, 50)))
        assert image.getpixel((5, 5))[1] > 80


@pytest.mark.asyncio
async def test_first_listing_image_has_priority_when_suitable(monkeypatch: pytest.MonkeyPatch) -> None:
    photos = [photo("red"), photo("blue")]
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls: photos[int(urls[0])])

    class Reviewer:
        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            return json.dumps({"photos": [{"index": i, "cover": True, "text_overlay": "none", "cover_certain": True, "uncertain": False,
                                            "regions": []} for i in range(len(images))]})

    assert await prepare_reviewed_photos(["0", "1"], Reviewer()) == photos


@pytest.mark.asyncio
async def test_uncertain_cover_is_not_used_when_later_photo_is_suitable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    photos = [photo("red"), photo("blue")]
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls: photos[int(urls[0])])

    class Reviewer:
        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            return json.dumps({"photos": [{"index": i, "cover": True,
                "text_overlay": "none", "cover_certain": i != 0, "uncertain": False, "regions": []}
                for i in range(len(images))]})

    assert await prepare_reviewed_photos(["0", "1"], Reviewer()) == [photos[1], photos[0]]


@pytest.mark.asyncio
async def test_review_failure_does_not_use_unchecked_photo(monkeypatch: pytest.MonkeyPatch) -> None:
    original = photo("red")
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls: original)

    class Reviewer:
        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            raise RuntimeError("unavailable")

    assert await prepare_reviewed_photos(["0"], Reviewer()) == []


@pytest.mark.asyncio
async def test_review_rejects_bad_coordinates() -> None:
    class Reviewer:
        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            return json.dumps({"photos": [{"index": 0, "cover": True, "text_overlay": "none", "cover_certain": True, "uncertain": False,
                                            "regions": [[0, 0, 1001, 200]]}]})

    with pytest.raises(ValueError):
        await review_images([photo("red")], Reviewer())


@pytest.mark.asyncio
async def test_review_ignores_overly_large_plate_region() -> None:
    class Reviewer:
        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            assert "Never mask the car manufacturer's emblem" in messages[0]["content"]
            return json.dumps({"photos": [{"index": 0, "cover": True, "text_overlay": "none", "cover_certain": True,
                "uncertain": False, "regions": [[100, 300, 900, 600]]}]})

    (result,) = await review_images([photo("red")], Reviewer())
    assert result.cover and result.uncertain and result.regions == []


@pytest.mark.asyncio
async def test_photo_batches_are_bounded_and_fail_independently() -> None:
    class Reviewer:
        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            assert len(images) <= 3
            if images[0] == b"0":
                raise TimeoutError
            return json.dumps({"photos": [{"index": i, "cover": i == 0,
                "text_overlay": "none", "cover_certain": True, "uncertain": False, "regions": []}
                for i in range(len(images))]})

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

    def download(urls: list[str]) -> bytes:
        requested.append(urls[0])
        return photos[int(urls[0]) % len(photos)]

    class Reviewer:
        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            return json.dumps({"photos": [{"index": i, "cover": True,
                "text_overlay": "none", "cover_certain": True, "uncertain": False, "regions": []}
                for i in range(len(images))]})

    monkeypatch.setattr("app.services.photo_review.proposal_photo", download)
    result = await prepare_reviewed_photos([str(i) for i in range(16)], Reviewer())
    assert requested == [str(i) for i in range(6)]
    assert result == photos


def test_mask_is_opaque_and_keeps_unrelated_pixels() -> None:
    original = photo("white")
    masked = mask_photo(original, [(400, 400, 600, 600)])
    with Image.open(BytesIO(masked)) as image:
        assert max(image.getpixel((50, 50))) < 40
        assert min(image.getpixel((5, 5))) > 240


def test_second_pass_skips_existing_mask_but_keeps_new_region() -> None:
    original = [(400, 400, 600, 500)]
    assert covered_by_existing_mask((410, 410, 590, 490), original)
    assert not covered_by_existing_mask((700, 100, 800, 200), original)


def test_mask_follows_perspective_instead_of_covering_bounding_box() -> None:
    original = photo("white")
    polygon = ((300, 300), (700, 400), (700, 500), (300, 400))
    masked = mask_photo(original, [polygon])
    with Image.open(BytesIO(masked)) as image:
        assert max(image.getpixel((50, 40))) < 45
        assert min(image.getpixel((65, 32))) > 230
        assert min(image.getpixel((35, 48))) > 230


@pytest.mark.asyncio
async def test_selection_finds_required_views_beyond_first_six(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    colors = ["red", "green", "blue", "yellow", "white", "black", "purple", "orange", "pink"]
    photos = [photo(color) for color in colors]
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo", lambda urls: photos[int(urls[0])]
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
                        "text_overlay": "none", "cover_certain": True,
                        "view": labels[index],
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
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls: original)

    class Reviewer:
        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": i,
                            "cover": True,
                            "text_overlay": "none", "cover_certain": True,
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
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls: photos[int(urls[0])])

    class Reviewer:
        async def run(self, messages, images):
            return json.dumps({"photos": [{"index": i, "cover": image == photos[0],
                "text_overlay": "none", "cover_certain": True, "view": "front" if image == photos[0] else "other",
                "view_certain": True, "uncertain": False, "regions": []}
                for i, image in enumerate(images)]})

    assert await prepare_reviewed_photos([str(i) for i in range(6)], Reviewer()) == photos


@pytest.mark.asyncio
async def test_prefers_clearest_dashboard_when_multiple_views_available(monkeypatch):
    photos = [photo("red"), photo("green"), photo("blue")]
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls: photos[int(urls[0])])

    class Reviewer:
        async def run(self, messages, images):
            result = []
            for i, image in enumerate(images):
                index = photos.index(image)
                result.append({"index": i, "cover": index == 0, "text_overlay": "none", "cover_certain": True,
                    "view": "front" if index == 0 else "dashboard", "view_certain": True,
                    "view_quality": [5, 2, 5][index], "uncertain": False, "regions": []})
            return json.dumps({"photos": result})

    result = await prepare_reviewed_photos(["0", "1", "2"], Reviewer())
    assert result[2] == photos[2]


@pytest.mark.asyncio
async def test_keeps_photos_with_watermarks_outside_plates(monkeypatch):
    photos = [photo('red'), photo('blue'), photo('green')]
    monkeypatch.setattr('app.services.photo_review.proposal_photo', lambda urls: photos[int(urls[0])])

    class Reviewer:
        async def run(self, messages, images):
            assert 'Watermarks and other text outside the plate do not' in messages[0]['content']
            return json.dumps({'photos': [{
                'index': i,
                'cover': image in (photos[0], photos[1]),
                'cover_certain': True,
                'uncertain': False,
                'text_overlay': 'prominent' if image == photos[0] else 'none',
                'regions': [],
            } for i, image in enumerate(images)]})

    result = await prepare_reviewed_photos(['0', '1', '2'], Reviewer())
    assert result == photos


@pytest.mark.asyncio
async def test_missing_overlay_classification_does_not_discard_photo(monkeypatch):
    original = photo('red')
    monkeypatch.setattr('app.services.photo_review.proposal_photo', lambda urls: original)

    class Reviewer:
        async def run(self, messages, images):
            return json.dumps({'photos': [{
                'index': 0, 'cover': True, 'cover_certain': True,
                'uncertain': False, 'regions': [],
            }]})

    assert await prepare_reviewed_photos(['0'], Reviewer()) == [original]


@pytest.mark.asyncio
async def test_final_plate_uncertainty_rejects_previously_selected_photo(monkeypatch):
    original = photo('red')
    monkeypatch.setattr('app.services.photo_review.proposal_photo', lambda urls: original)

    class Reviewer:
        calls = 0

        async def run(self, messages, images):
            self.calls += 1
            return json.dumps({'photos': [{
                'index': 0, 'cover': True, 'cover_certain': True,
                'uncertain': self.calls > 1,
                'regions': [],
            }]})

    assert await prepare_reviewed_photos(['0'], Reviewer()) == [None]


@pytest.mark.asyncio
async def test_searches_beyond_first_batch_when_plate_checks_are_uncertain(monkeypatch):
    photos = [photo(color) for color in ('red', 'green', 'blue', 'yellow', 'white', 'black', 'purple')]
    seen = []

    def download(urls):
        seen.append(urls[0])
        return photos[int(urls[0])]

    monkeypatch.setattr('app.services.photo_review.proposal_photo', download)

    class Reviewer:
        async def run(self, messages, images):
            return json.dumps({'photos': [{
                'index': index, 'cover': True, 'cover_certain': True,
                'uncertain': image != photos[6], 'regions': [],
            } for index, image in enumerate(images)]})

    assert await prepare_reviewed_photos([str(i) for i in range(7)], Reviewer()) == [photos[6]]
    assert seen == [str(i) for i in range(7)]


@pytest.mark.asyncio
async def test_unavailable_second_check_keeps_initially_verified_photo(monkeypatch):
    original = photo('red')
    monkeypatch.setattr('app.services.photo_review.proposal_photo', lambda urls: original)

    class Reviewer:
        calls = 0

        async def run(self, messages, images):
            self.calls += 1
            if self.calls > 1:
                raise TimeoutError('review unavailable')
            return json.dumps({'photos': [{
                'index': 0, 'cover': True, 'cover_certain': True,
                'uncertain': False, 'text_overlay': 'none', 'regions': [],
            }]})

    assert await prepare_reviewed_photos(['0'], Reviewer()) == [original]


@pytest.mark.asyncio
async def test_front_view_can_be_used_as_cover_when_cover_flag_is_false(monkeypatch):
    original = photo('red')
    monkeypatch.setattr('app.services.photo_review.proposal_photo', lambda urls: original)

    class Reviewer:
        async def run(self, messages, images):
            return json.dumps({'photos': [{
                'index': 0, 'cover': False, 'cover_certain': True,
                'view': 'front', 'view_certain': True, 'uncertain': False, 'regions': [],
            }]})

    assert await prepare_reviewed_photos(['0'], Reviewer()) == [original]


@pytest.mark.asyncio
async def test_second_front_photo_replaces_cover_rejected_in_final_check(monkeypatch):
    photos = [photo('red'), photo('blue')]
    monkeypatch.setattr('app.services.photo_review.proposal_photo', lambda urls: photos[int(urls[0])])

    class Reviewer:
        async def run(self, messages, images):
            final = 'Dark polygons are existing masks' in messages[1]['content']
            return json.dumps({'photos': [{
                'index': i, 'cover': True, 'cover_certain': True,
                'view': 'front', 'view_certain': True,
                'uncertain': final and image == photos[0], 'regions': [],
            } for i, image in enumerate(images)]})

    result = await prepare_reviewed_photos(['0', '1'], Reviewer())
    assert result[0] == photos[1]


@pytest.mark.asyncio
async def test_no_diagonal_cover_keeps_interior_in_gallery(monkeypatch):
    original = photo('red')
    monkeypatch.setattr('app.services.photo_review.proposal_photo', lambda urls: original)

    class Reviewer:
        async def run(self, messages, images):
            return json.dumps({'photos': [{
                'index': 0, 'cover': False, 'cover_certain': True,
                'view': 'dashboard', 'view_certain': True, 'uncertain': False, 'regions': [],
            }]})

    result = await prepare_reviewed_photos(['0'], Reviewer())
    assert result[0] is None
    assert [image for image in result if image is not None] == [original]
