import json
from dataclasses import replace

import pytest
from app.services.photo_review import (
    review_images,
)
from app.services.photo_rules import (
    PhotoReview,
    parse_review_response,
    select_photo_indexes,
    verified_seat_color,
)
from support.photos import photo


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
