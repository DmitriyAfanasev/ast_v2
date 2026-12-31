"""Проверка пожеланий по цвету на пути от письма до выбора автомобиля для КП."""

import json
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from io import BytesIO
from unittest.mock import AsyncMock, Mock

import pytest
from app.core.config import Settings
from app.domain.markup import Markup
from app.domain.photo_colors import (
    PaintFinish,
    photo_color_requirements,
)
from app.domain.schemas import CarListing, CarSearchFilters
from app.llm.vehicle_request import extract_request
from app.offers.diagnostics.report import OfferDiagnostics, describe_photo_color_rejection
from app.offers.search.attempts import offer_search_attempts
from app.offers.search.filters import marketplace_filters
from app.offers.selection.eligibility import listing_rejections
from app.providers.codex_search import CodexSearchProvider
from app.services.offer_workflow import prepare_offer
from app.services.photo_review import ProcessedPhotos, ReviewedPhotos, prepare_reviewed_photos
from app.services.photo_rules import (
    PhotoReview,
    parse_review_response,
    verified_body_color,
    verified_finish,
)
from PIL import Image


@pytest.mark.parametrize(
    ("text", "preferences", "body", "interior"),
    [
        ("Е 300 или Е 350 черный на белом, бензин", "", ("black",), ("white",)),
        ("желательно чёрный на бежевом", "", ("black",), ("beige",)),
        ("белый салон", "белый салон", (), ("white",)),
        ("салон белый или бежевый", "", (), ("white", "beige")),
        ("Cayenne Coupe рестайлинг светлый салон, по возможности светлый цвет", "", (), ("white", "beige")),
        ("салон светлый", "", (), ("white", "beige")),
        ("светлый салон только белый", "", (), ("white",)),
        ("не нужен светлый салон", "", (), ()),
        ("желательно синего или серого цвета", "синего или серого цвета", ("blue", "grey"), ()),
        ("желательно дешевле", "желательно дешевле", (), ()),
        ("чёрные диски", "чёрные диски", (), ()),
        ("Black Edition", "Black Edition", (), ()),
    ],
)
async def test_color_request_from_email(
    text: str,
    preferences: str,
    body: tuple[str, ...],
    interior: tuple[str, ...],
) -> None:
    """Различает цвет сидений и краску, когда модель сохранила лишь свободный текст."""
    client = AsyncMock()
    client.complete.return_value = json.dumps(
        {"brand": "Mercedes-Benz", "model": "E-Class", "preferences": preferences},
    )
    filters = await extract_request("Mercedes-Benz " + text, client)
    colors = photo_color_requirements(filters)
    assert colors.body.allowed == body
    assert colors.interior.allowed == interior
    assert colors.requested == bool(body or interior)
    if "желательно" in text:
        assert filters.color is None


@pytest.mark.parametrize("light", ["light", "светлый"])
def test_light_interior_from_saved_request(light: str) -> None:
    """Принимает только белую или бежевую обивку с учётом явных исключений."""
    filters = CarSearchFilters(interior_colors=[light])
    rule = photo_color_requirements(filters).interior
    assert rule.accepts("white") and rule.accepts("beige")
    assert not any(rule.accepts(color) for color in ("black", "grey", None))
    filters.excluded_interior_colors = ["beige"]
    restricted = photo_color_requirements(filters).interior
    assert restricted.accepts("white") and not restricted.accepts("beige")


@pytest.mark.parametrize(
    ("brand", "model", "request_color", "parsed", "base", "finish"),
    [
        ("Zeekr", "8X", "серый матовый", "серый матовый", "grey", PaintFinish("matte")),
        ("BMW", "X5", "матовый чёрный", "black", "black", PaintFinish("matte")),
        ("BMW", "X5", "сатиновый чёрный", "satin black", "black", PaintFinish("matte")),
        ("Audi", "Q7", "синий полуматовый", "blue", "blue", PaintFinish("matte")),
        ("Audi", "Q7", "синий глянец", "gloss blue", "blue", PaintFinish("gloss")),
        ("Kia", "K5", "белый перламутр", "pearl white", "white", PaintFinish(effect="pearl")),
    ],
)
async def test_finish_is_checked_after_base_color(
    brand: str,
    model: str,
    request_color: str,
    parsed: str,
    base: str,
    finish: PaintFinish,
) -> None:
    """Пропускает базовый цвет до снимков и требует подтверждения покрытия до расширения."""
    client = AsyncMock()
    client.complete.return_value = json.dumps({"brand": brand, "model": model, "color": parsed})
    filters = await extract_request(f"{brand} {model}, {request_color}", client)
    assert marketplace_filters(filters).search_colors == [base]
    listing = CarListing(
        source="auto_ru",
        external_id="1134080536-826619fc",
        brand=brand,
        model=model,
        price=Decimal(11_450_000),
        currency="RUB",
        country="RU",
        color=base,
    )
    assert not list(listing_rejections(listing, filters))
    listing.color = "red"
    assert "color" in listing_rejections(listing, filters)
    rules = photo_color_requirements(filters)
    assert describe_photo_color_rejection(rules, base, None, finish) is None
    assert describe_photo_color_rejection(rules, base, None)
    opposite = "gloss" if finish.sheen == "matte" else "matte"
    assert describe_photo_color_rejection(rules, base, None, PaintFinish(opposite))
    relaxed = next(f for f in offer_search_attempts(filters) if f.sort_by_price)
    assert not photo_color_requirements(relaxed).requested


def test_finish_requires_matching_exterior_evidence() -> None:
    """Не засчитывает салон, неопределённые или противоречивые оценки блеска."""
    photos = [
        {
            "index": i,
            "view": view,
            "view_certain": True,
            "cover": False,
            "cover_certain": True,
            "uncertain": False,
            "regions": [],
            "body_color": "grey",
            "body_finish": finish,
        }
        for i, (view, finish) in enumerate(
            [("front", "satin"), ("dashboard", "matte"), ("exterior", "matte"), ("front", "gloss")],
        )
    ]
    reviews = parse_review_response(json.dumps({"photos": photos}), len(photos))
    assert verified_finish(reviews[:2], "grey") == PaintFinish()
    assert verified_finish(reviews[:3], "grey") == PaintFinish("matte")
    assert verified_finish(reviews, "grey") == PaintFinish()


def test_body_color_needs_consistent_exterior_photos() -> None:
    """Отбрасывает плохие, противоречивые и неподходящие ракурсы кузова."""
    front = PhotoReview(
        cover=True,
        cover_certain=True,
        uncertain=False,
        regions=[],
        view="front",
        view_certain=True,
        body_color="black",
    )
    side = replace(front, view="exterior")
    assert verified_body_color([front, side]) == "black"
    assert verified_body_color([front, side, replace(side, body_color="blue")]) is None
    assert (
        verified_body_color(
            [
                front,
                replace(side, view="dashboard"),
                replace(side, view_quality=2),
                replace(side, review_failed=True),
                replace(side, view_certain=False),
            ],
        )
        is None
    )


async def test_supplemental_search_targets_requested_seats() -> None:
    """Ищет разрешённую обивку, не подставляя цвета по умолчанию из других заявок."""
    client = AsyncMock()
    client.complete_structured.return_value = '{"status":"ok","urls":[]}'
    provider = CodexSearchProvider(client=client, auto_ru=AsyncMock(), drom=AsyncMock())
    filters = CarSearchFilters(
        brand="Mercedes-Benz",
        model="E-Class",
        interior_colors=["белый", "бежевый"],
        excluded_interior_colors=["beige"],
    )
    await provider.search_additional(filters)
    prompt = client.complete_structured.await_args.args[0][0]["content"]
    queries = json.loads(prompt.split("Фильтры: ")[-1])["search_queries"]
    assert queries and all("салон белый" in query for query in queries)


def test_preferred_body_colors_need_photo_confirmation() -> None:
    """Исключение имеет приоритет над альтернативами, неизвестный цвет не подходит."""
    filters = CarSearchFilters(
        preferred_body_colors=["чёрный", "серый", "белый"],
        excluded_body_colors=["grey"],
    )
    colors = photo_color_requirements(filters)
    assert colors.body.accepts("black")
    assert colors.body.accepts("white")
    assert not colors.body.accepts("grey")
    assert not colors.body.accepts(None)
    assert colors.interior.accepts(None)


@pytest.mark.parametrize(
    ("seat_color", "dark_option", "accepted"),
    [
        ("black", False, True),
        (None, False, False),
        (None, True, True),
        ("brown", True, False),
    ],
)
async def test_matte_sample(
    monkeypatch: pytest.MonkeyPatch,
    seat_color: str | None,
    dark_option: bool,
    accepted: bool,
) -> None:
    """Проверяет сатин и салон в конце галереи до подготовки КП по заявке с матовым кузовом."""
    images = []
    for i in range(9):
        data = BytesIO()
        Image.new("RGB", (40, 30), (i * 20, 0, 0)).save(data, "PNG")
        images.append(data.getvalue())
    front = PhotoReview(
        True, True, False, [], view="front", view_certain=True, body_color="grey",
        finish=PaintFinish("satin"),
    )
    side = replace(front, view="exterior", cover=False, finish=PaintFinish("matte"))
    seat = replace(
        front,
        view="rear_seats",
        cover=False,
        body_color=None,
        interior_color=seat_color,
    )
    client = AsyncMock()
    client.run.return_value = json.dumps(
        {"exterior": [0, 1, 2], "seats": [7, 8] if seat_color else []},
    )
    sample = [front, side, side]
    if seat_color:
        sample.extend([seat, replace(seat, view="dashboard", interior_color="black")])
    review = AsyncMock(side_effect=[sample, [replace(side, view="door")] * (9 - len(sample))])
    retouch = AsyncMock(return_value=ProcessedPhotos(dict(enumerate(images)), {}, {}))
    monkeypatch.setattr(
        "app.services.photo_review.load_photo_batch",
        AsyncMock(return_value=images),
    )
    monkeypatch.setattr("app.services.photo.inspection.review_in_batches", review)
    monkeypatch.setattr("app.services.photo_review.process_selected_photos", retouch)
    filters = CarSearchFilters(color="серый матовый", interior_colors=["black"])
    car = CarListing(
        source="auto_ru",
        external_id="1134080536-826619fc",
        brand="Zeekr",
        model="8X",
        price=Decimal(11_450_000),
        currency="RUB",
        country="RU",
        extra={"catalog_equipment": ["Темный салон"] if dark_option else []},
    )
    requirements = photo_color_requirements(filters)
    result = await prepare_reviewed_photos(
        [str(i) for i in range(9)],
        client,
        colors=requirements.for_listing(car),
    )
    assert result.finish == PaintFinish("matte")
    if accepted and seat_color:
        assert result and result.verified_interior_color == "black"
        assert review.await_args_list[0].args[0][:5] == images[:3] + images[7:]
    elif accepted:
        assert result and result.catalog_interior_color == "black"
        assert result.verified_interior_color is None
        car.description_original = "Салон: коричневый"
        assert requirements.for_listing(car).catalog_interior is None
        car.description_original = ""
        car.extra["attributes"] = {"Цвет салона": "бежевый"}
        assert requirements.for_listing(car).catalog_interior is None
    else:
        assert not result and result.verified_interior_color is None
        assert result.catalog_interior_color is None
        retouch.assert_not_awaited()


@pytest.mark.parametrize("finish_mismatch", [False, True])
async def test_gallery_continues_until_both_colors_can_be_checked(
    monkeypatch: pytest.MonkeyPatch,
    finish_mismatch: bool,
) -> None:
    """Догружает обивку только пока подтверждённое покрытие не исключило машину."""
    front = PhotoReview(
        cover=True,
        cover_certain=True,
        uncertain=False,
        regions=[],
        view="front",
        view_certain=True,
        body_color="black",
        categorized=True,
        finish=PaintFinish("gloss"),
    )
    seats = replace(front, cover=False, view="rear_seats", body_color=None, interior_color="beige")
    first = [
        front,
        replace(front, view="exterior"),
        seats,
        replace(seats, view="door"),
        replace(seats, view="dashboard", interior_color=None),
        replace(front, view="exterior"),
    ]
    review = AsyncMock(side_effect=[first, [replace(seats, view="dashboard")]])
    retouch = AsyncMock()
    monkeypatch.setattr("app.services.photo_review.proposal_photo", lambda urls, *_: urls[0].encode())
    monkeypatch.setattr("app.services.photo_review.remove_drom_watermark", lambda url, image: image)
    monkeypatch.setattr("app.services.photo.inspection.review_in_batches", review)
    monkeypatch.setattr("app.services.photo_review.process_selected_photos", retouch)
    colors = photo_color_requirements(
        CarSearchFilters(
            color="чёрный матовый" if finish_mismatch else "black",
            interior_colors=["white"],
        ),
    )
    images = await prepare_reviewed_photos(
        [str(i) for i in range(7)],
        AsyncMock(),
        colors=colors,
    )
    assert not images
    assert images.verified_body_color == "black"
    if finish_mismatch:
        assert images.finish == PaintFinish("gloss")
        assert images.verified_interior_color is None
    else:
        assert images.verified_interior_color == "beige"
    assert review.await_count == (1 if finish_mismatch else 2)
    retouch.assert_not_awaited()


@pytest.mark.usefixtures("offline_engine_catalog")
@pytest.mark.parametrize("matte", [False, True])
async def test_only_photo_confirmed_car_reaches_pdf(
    monkeypatch: pytest.MonkeyPatch,
    matte: bool,
) -> None:
    """Проверяет даже заявленные продавцом цвета и переходит к следующей пятёрке."""
    cars = [
        CarListing(
            source="drom",
            external_id=str(index),
            source_url=f"https://example.com/{index}",
            brand="Mercedes-Benz",
            model="E-Class",
            year=datetime.now().year,
            price=Decimal(9_000_000 + index),
            currency="RUB",
            country="RU",
            color="black" if index < 5 else None,
            photos=[f"https://example.com/{index}.jpg"],
            equipment=["Подогрев сидений"],
            extra={"attributes": {"Цвет салона": "белый"}},
        )
        for index in range(7 if matte else 6)
    ]
    provider = AsyncMock()
    provider.search.return_value = cars
    provider.get_listing.side_effect = lambda key: cars[int(key)]
    filters = CarSearchFilters(
        brand="Mercedes-Benz",
        model="E-Class",
        color="чёрный матовый" if matte else "black",
        interior_colors=["white"],
    )
    review = AsyncMock(
        side_effect=[
            ReviewedPhotos(
                [b"cover"],
                verified_body_color=paint,
                verified_interior_color=seat,
                finish=PaintFinish(sheen),
            )
            for paint, seat, sheen in [
                ("blue", "white", "matte"),
                ("black", "beige", "matte"),
                ("black", None, "matte"),
                (None, "white", None),
                ("black", "red", "matte"),
                ("black", "white", "gloss"),
                ("black", "white", "matte"),
            ]
        ],
    )
    render = Mock(return_value=b"offer")
    monkeypatch.setattr("app.services.offer_workflow.get_provider", lambda _: provider)
    monkeypatch.setattr(
        "app.services.offer_workflow.extract_request",
        AsyncMock(return_value=filters),
    )
    monkeypatch.setattr("app.services.offer_workflow.prepare_reviewed_photos", review)
    monkeypatch.setattr("app.services.offer_workflow.render_offer", render)
    diagnostics = OfferDiagnostics()
    offer = await prepare_offer(
        "Mercedes-Benz чёрный на белом",
        Settings(enabled_providers="drom"),
        Decimal(0),
        Markup(Decimal(0), Decimal(0)),
        diagnostics=diagnostics,
    )
    assert offer is not None and offer.listing_url == cars[-1].source_url
    render.assert_called_once()
    assert review.await_count == len(cars)
    if matte:
        assert "покрытие кузова — глянцевое, в заявке — матовое" in diagnostics.summary()
    assert "цвет салона — бежевый, в заявке — белый" in diagnostics.summary()
    assert "цвет кузова — синий, в заявке — чёрный" in diagnostics.summary()
    assert "не удалось подтвердить цвет салона" in diagnostics.summary()
    assert "не удалось подтвердить цвет кузова" in diagnostics.summary()
