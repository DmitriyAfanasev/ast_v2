"""Проверяет расход лимита ретуши в первую очередь на обложку КП."""

import json
from dataclasses import replace
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from app.services.photo_review import PhotoReview, prepare_reviewed_photos
from PIL import Image
from test_photo_review import photo


@pytest.mark.parametrize("extra_view", ["rear_seats", "other"])
@pytest.mark.parametrize("result", ["clean", "text", "artifacts", "changed"])
async def test_retry_sign_before_editing_details(
    monkeypatch: pytest.MonkeyPatch,
    extra_view: str,
    result: str,
) -> None:
    """Повторно обрабатывает исходную обложку и отклоняет неудачную вторую версию."""
    front, extra = photo("red"), photo("yellow")
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo",
        lambda urls: {"front": front, "detail": extra}[urls[0]],
    )
    cover = PhotoReview(
        cover=True,
        cover_certain=True,
        uncertain=False,
        regions=[(300, 600, 450, 700)],
        view="front",
        view_certain=True,
        categorized=True,
        text_unsafe=False,
        text_regions=[((50, 50), (400, 50), (400, 180), (50, 180))],
        dealer_brand_visible=True,
    )
    detail = replace(cover, cover=False, view=extra_view, regions=[])
    clean = replace(cover, dealer_brand_visible=False, regions=[], text_regions=[])
    unsafe = replace(clean, text_unsafe=True)
    residual = replace(unsafe, dealer_brand_visible=True)
    final = {"text": residual, "artifacts": unsafe}.get(result, clean)
    reviews = AsyncMock(
        side_effect=[
            [detail, cover],
            [residual, replace(detail, text_unsafe=True)],
            [residual if extra_view == "rear_seats" else unsafe],
            [final],
        ],
    )
    monkeypatch.setattr("app.services.photo_review.review_in_batches", reviews)

    client = AsyncMock()
    client.edit_image = AsyncMock(side_effect=[photo("blue"), photo("green")])
    client.run.return_value = json.dumps(
        {"vehicle_unchanged": result != "changed", "same_framing": True},
    )
    photos = await prepare_reviewed_photos(["detail", "front"], client)

    first, second = client.edit_image.await_args_list
    assert first.args[1] == second.args[1]
    assert first.args[0] != second.args[0]
    with Image.open(BytesIO(first.args[1])) as source:
        assert source.getpixel((38, 65)) == pytest.approx((24, 24, 24), abs=15)
        assert source.getpixel((50, 35)) == pytest.approx((254, 0, 0), abs=4)
    if result == "clean":
        assert photos[0] is not None
        with Image.open(BytesIO(photos[0])) as output:
            assert output.getpixel((38, 65)) == pytest.approx((24, 24, 24), abs=15)
            assert output.getpixel((20, 10)) == pytest.approx((0, 128, 1), abs=12)
            assert output.getpixel((50, 35)) == pytest.approx((254, 0, 0), abs=4)
    else:
        assert photos == [None]
    assert client.run.await_count == int(result in {"clean", "changed"})


async def test_alternative_exterior_before_interior(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Отдаёт второй вызов редактора внешнему виду даже при более раннем кадре салона."""
    images = [photo(color) for color in ("red", "yellow", "blue")]
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo",
        lambda urls: images[int(urls[0])],
    )
    front = PhotoReview(
        cover=True,
        cover_certain=True,
        uncertain=False,
        regions=[],
        view="front",
        view_certain=True,
        categorized=True,
        text_unsafe=True,
        dealer_brand_visible=True,
    )
    seats = replace(front, view="rear_seats", cover=False)
    exterior = replace(front, view="exterior", cover=False)
    clean = replace(exterior, text_unsafe=False, dealer_brand_visible=False)
    monkeypatch.setattr(
        "app.services.photo_review.review_in_batches",
        AsyncMock(side_effect=[[front, seats, exterior], [], [front], [clean]]),
    )
    client = AsyncMock()
    client.edit_image = AsyncMock(return_value=photo("green"))
    client.run.return_value = '{"vehicle_unchanged":true,"same_framing":true}'
    photos = await prepare_reviewed_photos(["0", "1", "2"], client)
    assert [call.args[1] for call in client.edit_image.await_args_list] == [images[0], images[2]]
    assert photos[0] is not None
