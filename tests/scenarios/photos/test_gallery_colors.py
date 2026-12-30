import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from app.domain.photo_colors import photo_color_requirements
from app.domain.schemas import CarSearchFilters
from app.services.photo_review import (
    prepare_reviewed_photos,
)
from app.services.photo_rules import (
    PhotoReview,
)
from support.photos import photo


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
        "app.services.photo.inspection.review_in_batches",
        AsyncMock(return_value=[review, replace(review, view="rear_seats")]),
    )
    monkeypatch.setattr("app.services.photo_review.process_selected_photos", retouch)
    filters = CarSearchFilters(excluded_interior_colors=["red"])
    result = await prepare_reviewed_photos(
        ["front", "rear"], AsyncMock(), colors=photo_color_requirements(filters),
    )
    assert result == [] and result.verified_interior_color == "red"
    retouch.assert_not_called()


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
