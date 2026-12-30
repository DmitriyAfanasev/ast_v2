"""Проверяет расход лимита ретуши в первую очередь на обложку КП."""

import json
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from app.infra.file_cache import FileCache
from app.llm.codex_cli import CodexClient
from app.services.cover_cache import CoverCache
from app.services.photo_review import prepare_reviewed_photos
from app.services.photo_rules import PhotoReview
from app.services.result_cache import AnalysisCache
from PIL import Image
from support.photos import photo


@pytest.mark.parametrize("retry_accepted", [True, False])
async def test_first_front_before_side_and_cache(
    monkeypatch: pytest.MonkeyPatch,
    retry_accepted: bool,
) -> None:
    """Повторяет первый кадр при следах ретуши и сохраняет только принятую обложку."""
    images = {"front": photo("red"), "side": photo("blue"), "other": photo("yellow")}
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls, *_: images[urls[0]])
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
    side = replace(front, view="exterior", cover=False)
    artifact = replace(front, dealer_brand_visible=False)
    clean = replace(artifact, text_unsafe=False)
    reviews = [[front, side], [], [artifact], [clean if retry_accepted else artifact]]
    if not retry_accepted:
        reviews.append([replace(clean, view="exterior", cover=False)])
    review = AsyncMock(side_effect=reviews)
    monkeypatch.setattr("app.services.photo.inspection.review_in_batches", review)
    client = AsyncMock(spec=CodexClient)
    client.edit_image.return_value = photo("green")
    client.run.return_value = '{"vehicle_unchanged":true,"same_framing":true}'
    storage = AsyncMock()
    storage.get.return_value = None
    cache = CoverCache(storage)
    photos = await prepare_reviewed_photos(["front", "side"], client, cache)
    assert photos[0] is not None
    expected = ["front", "front"] if retry_accepted else ["front", "front", "side"]
    assert [call.args[1] for call in client.edit_image.await_args_list] == [
        images[key] for key in expected
    ]
    client.run.assert_awaited_once()
    if not retry_accepted:
        storage.set.assert_not_awaited()
        return
    storage.set.assert_awaited_once()
    key, entry, ttl = storage.set.await_args.args
    assert key == cache.key(images["front"]) and ttl == 86400
    storage.get.return_value = entry
    review.side_effect = [[front]]
    client.reset_mock()
    repeated = await prepare_reviewed_photos(["front"], client, cache)
    assert repeated[0] == photos[0]
    client.edit_image.assert_not_awaited()
    assert await cache.get(images["other"]) is None
    storage.get.return_value = entry[:-10]
    assert await cache.get(images["front"]) is None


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
        lambda urls, *_: {"front": front, "detail": extra}[urls[0]],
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
    monkeypatch.setattr("app.services.photo.inspection.review_in_batches", reviews)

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


async def test_alternative_exterior_before_interior(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отдаёт второй вызов редактора внешнему виду даже при более раннем кадре салона."""
    images = [photo(color) for color in ("red", "yellow", "blue")]
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo",
        lambda urls, *_: images[int(urls[0])],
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
        "app.services.photo.inspection.review_in_batches",
        AsyncMock(side_effect=[[front, seats, exterior], [], [front], [clean]]),
    )
    client = AsyncMock()
    client.edit_image = AsyncMock(return_value=photo("green"))
    client.run.return_value = '{"vehicle_unchanged":true,"same_framing":true}'
    photos = await prepare_reviewed_photos(["0", "1", "2"], client)
    assert [call.args[1] for call in client.edit_image.await_args_list] == [images[0], images[2]]
    assert photos[0] is not None


async def test_cached_mail_retouch_requires_verified_image(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Отказ сверки не блокирует повтор, принятый снимок переиспользуется для той же модели."""
    original = photo("red")
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda *_: original)
    front = PhotoReview(
        True, True, False, [], view="front", view_certain=True, categorized=True,
        text_unsafe=True, dealer_brand_visible=True,
    )
    clean = replace(front, text_unsafe=False, dealer_brand_visible=False)
    reviews = AsyncMock(side_effect=[[front], [], [clean]] * 3 + [[front], []])
    monkeypatch.setattr("app.services.photo.inspection.review_in_batches", reviews)
    client = AsyncMock(spec=CodexClient)
    client.edit_image.return_value = photo("green")
    client.run.side_effect = [
        '{"vehicle_unchanged":false,"same_framing":true}',
        '{"vehicle_unchanged":true,"same_framing":true}',
        '{"vehicle_unchanged":true,"same_framing":true}',
    ]
    storage = FileCache(tmp_path)
    cache = AnalysisCache(storage, "model", "medium")
    rejected = await prepare_reviewed_photos(["front"], client, cache=cache, prioritize_cover=True)
    assert not rejected or not rejected[0]
    accepted = await prepare_reviewed_photos(["front"], client, cache=cache, prioritize_cover=True)
    assert accepted[0]
    other = AnalysisCache(storage, "other", "medium")
    await prepare_reviewed_photos(["front"], client, cache=other, prioritize_cover=True)
    repeated = await prepare_reviewed_photos(["another-url"], client, cache=cache, prioritize_cover=True)
    assert repeated[0] == accepted[0]
    assert client.edit_image.await_count == 3
