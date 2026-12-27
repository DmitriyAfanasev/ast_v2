"""Проверки отбора оригиналов до ретуши почтового КП."""

import json

import pytest
from app.services.photo.codex_gallery import prepare_reviewed_photos
from test_photo_review import photo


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
            if messages[0]["content"].startswith("Compare the first"):
                return json.dumps({"vehicle_unchanged": outcome != "changed", "same_framing": True})
            final = any("final check" in m["content"] for m in messages)
            if not final:
                screened.update(images)
            rows = []
            for i, image in enumerate(images):
                plate = outcome == "plate" if final else image in photos[:3]
                rows.append(
                    {
                        "index": i,
                        "vehicle_photo": image != photos[0],
                        "cover": outcome != "no_cover" and (final or image == photos[1]),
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
