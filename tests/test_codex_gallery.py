"""Проверки отбора оригиналов до ретуши почтового КП."""

import asyncio
import json
from io import BytesIO

import pytest
from app.services.photo.codex_gallery import prepare_reviewed_photos
from PIL import Image
from test_photo_review import photo, rgb_pixel


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["ok", "plate", "changed", "no_cover", "retry"])
async def test_only_selected_cover_is_edited_after_review(
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    """Отсекает лишние кадры до ретуши и запрещает подмену неудачной обложки оригиналом."""
    photos = [photo(c) for c in ("red", "blue", "pink", "green", "white", "black", "gold", "lime")]
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo",
        lambda urls, *_: photos[int(urls[0])],
    )
    screened: set[bytes] = set()
    edits: list[tuple[int, bytes]] = []

    class Client:
        """Имитирует оценку галереи с одним подходящим ракурсом обложки."""

        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            """Описывает исходные кадры, остаточный номер или изменение автомобиля."""
            if "consecutive pairs" in messages[0]["content"]:
                return json.dumps(
                    {
                        "pairs": [
                            {
                                "index": 0,
                                "vehicle_unchanged": outcome != "changed",
                                "same_framing": True,
                                "plates_hidden": outcome != "plate",
                                "text_removed": True,
                            }
                        ]
                    }
                )
            screened.update(images)
            rows = []
            for i, image in enumerate(images):
                plate = image in photos[:3]
                rows.append(
                    {
                        "index": i,
                        "vehicle_photo": image != photos[0],
                        "cover": outcome != "no_cover" and image == photos[1],
                        "cover_certain": True,
                        "uncertain": False,
                        "regions": [[200, 400, 480, 500]] if plate else [],
                        "text_unsafe": False,
                        "dealer_brand_visible": False,
                    }
                )
            return json.dumps({"photos": rows})

        async def edit_image(self, prompt: str, image: bytes) -> bytes:
            """Запоминает объём проверки к началу редактирования."""
            edits.append((len(screened), image))
            if outcome == "retry" and len(edits) == 1:
                raise TimeoutError
            return photo("gray")

    result = await prepare_reviewed_photos([str(i) for i in range(len(photos))], Client())
    attempts = {"no_cover": 0, "ok": 1}.get(outcome, 2)
    assert edits == [(len(photos), photos[1])] * attempts
    if outcome in ("ok", "retry"):
        assert result[0] and result[0] not in photos
        assert result[1:] == photos[3:]
    else:
        assert not result or result[0] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [False, True])
async def test_parallel_retouch_matches_verdict_to_original(
    monkeypatch: pytest.MonkeyPatch,
    duplicate: bool,
) -> None:
    """Исключает кадр с рекламой и запрещает принятие пар с повторным индексом."""
    originals = [photo("blue"), photo("green"), photo("yellow")]
    monkeypatch.setattr(
        "app.services.photo_review.proposal_photo",
        lambda urls, *_: originals[int(urls[0])],
    )
    started = set()
    both_started = asyncio.Event()
    comparisons = []

    class Client:
        """Завершает две ретуши вместе и возвращает заключения в обратном порядке."""

        async def edit_image(self, prompt: str, image: bytes) -> bytes:
            """Ожидает одновременного запуска двух редакторов."""
            started.add(image)
            if len(started) == 2:
                both_started.set()
            await both_started.wait()
            return photo("black")

        async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
            """Считает первый оригинал чистой обложкой, а вторую ретушь неудачной."""
            if images == originals:
                return json.dumps(
                    {
                        "photos": [
                            {
                                "index": i,
                                "cover": i == 0,
                                "cover_certain": True,
                                "uncertain": False,
                                "text_unsafe": False,
                                "vehicle_photo": True,
                                "dealer_brand_visible": False,
                                "regions": [[200, 400, 480, 500]] if i else [],
                            }
                            for i in range(len(images))
                        ]
                    }
                )
            comparisons.append(images[::2])
            return json.dumps(
                {
                    "pairs": [
                        {
                            "index": i,
                            "same_framing": True,
                            "plates_hidden": True,
                            "text_removed": i == 0,
                            "vehicle_unchanged": True,
                        }
                        for i in ([0, 0] if duplicate else [1, 0])
                    ]
                }
            )

    async with asyncio.timeout(3):
        result = await prepare_reviewed_photos(["0", "1", "2"], Client())
    assert comparisons == [originals[1:]]
    assert result[0] == originals[0]
    if duplicate:
        assert len(result) == 1
    else:
        assert len(result) == 2 and result[1]
        with Image.open(BytesIO(result[1])) as edited:
            assert rgb_pixel(edited, (5, 5))[1] > 100
            assert max(rgb_pixel(edited, (33, 45))) < 20
