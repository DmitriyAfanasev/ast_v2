import json

import pytest
from app.services.photo_review import (
    prepare_reviewed_photos,
    review_in_batches,
)
from support.photos import photo
from support.reviewer import SuitablePhotosReviewer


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
