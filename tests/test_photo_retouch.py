import json
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from app.documents.drom_watermark import remove_drom_watermark, watermark_templates
from app.services.photo.image_ops import mask_photo
from app.services.photo_review import (
    prepare_reviewed_photos,
)
from app.services.photo_rules import (
    Region,
    covered_by_existing_mask,
)
from PIL import Image, ImageDraw
from support.photos import photo, rgb_pixel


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
async def test_keeps_photos_with_unrelated_text_outside_plates(monkeypatch):
    photos = [photo("red"), photo("blue"), photo("green")]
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
                text = [[[145, 295], [215, 295], [215, 498], [145, 498]]]
            else:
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
        (True, False, True, False, None, True, True),
        (True, False, True, True, None, True, True),
        (False, False, False, False, None, True, False),
        (True, True, False, False, None, True, False),
        (True, False, True, False, "sign", True, True),
        (True, False, True, False, "edge_plate", True, True),
        (True, True, False, False, "edge_plate", True, False),
        (True, False, True, False, None, False, True),
        (True, True, False, False, None, False, False),
    ],
)
async def test_agent_retouch_requires_vehicle_and_branding_checks(
    monkeypatch: pytest.MonkeyPatch,
    same_vehicle: bool,
    remaining_brand: bool,
    has_safe_regions: bool,
    local_residual: bool,
    agent_residual: str | None,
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
                        if agent_residual == "edge_plate":
                            assert max(rgb_pixel(blended, (3, 54))) < 45
                return json.dumps({"vehicle_unchanged": same_vehicle, "same_framing": True})
            final = images[0] != original
            if final and self.calls:
                self.edited_checks += 1
            small_residue = bool(agent_residual) and final and self.edited_checks == 1
            unremoved = remaining_brand or small_residue or (local_residual and not self.calls)
            regions = (
                [[[400, 400], [600, 400], [600, 600], [400, 600]]]
                if has_safe_regions and not final
                else []
            )
            plates = []
            if small_residue and agent_residual == "sign":
                regions = [[[650, 200], [680, 200], [680, 260], [650, 260]]]
            if small_residue and agent_residual == "edge_plate":
                plates = [[[0, 510], [70, 510], [70, 570], [0, 570]]]
            return json.dumps(
                {
                    "photos": [
                        {
                            "index": 0,
                            "cover": final or initial_cover,
                            "cover_certain": final or initial_cover,
                            "uncertain": False,
                            "regions": plates,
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
            entries = []
            for i, image in enumerate(images):
                has_text = image == photos[0] or image not in photos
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
            final = images[0] != original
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
