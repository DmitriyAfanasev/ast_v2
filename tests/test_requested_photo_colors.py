"""Проверка пожеланий по цвету на пути от письма до выбора автомобиля для КП."""

import json
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest
from app.core.config import Settings
from app.domain.photo_colors import ColorRule, PhotoColorRequirements, photo_color_requirements
from app.domain.schemas import CarListing, CarSearchFilters
from app.llm.leasing import extract_request
from app.providers.codex_search import CodexSearchProvider
from app.services.leasing_workflow import prepare_offer
from app.services.offer_diagnostics import OfferDiagnostics
from app.services.photo_review import ReviewedPhotos, prepare_reviewed_photos
from app.services.photo_rules import PhotoReview, verified_body_color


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


async def test_gallery_continues_until_both_colors_can_be_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """После шести пригодных кадров догружает обивку и исключает бежевую до ретуши."""
    front = PhotoReview(
        cover=True,
        cover_certain=True,
        uncertain=False,
        regions=[],
        view="front",
        view_certain=True,
        body_color="black",
        categorized=True,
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
    monkeypatch.setattr("app.services.photo_review.review_in_batches", review)
    monkeypatch.setattr("app.services.photo_review.process_selected_photos", retouch)
    colors = PhotoColorRequirements(ColorRule(("black",)), ColorRule(("white",)))
    images = await prepare_reviewed_photos(
        [str(i) for i in range(7)],
        AsyncMock(),
        colors=colors,
    )
    assert not images
    assert (images.verified_body_color, images.verified_interior_color) == ("black", "beige")
    assert review.await_count == 2
    retouch.assert_not_awaited()


@pytest.mark.usefixtures("offline_engine_catalog")
async def test_only_photo_confirmed_car_reaches_pdf(monkeypatch: pytest.MonkeyPatch) -> None:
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
        for index in range(6)
    ]
    provider = AsyncMock()
    provider.search.return_value = cars
    provider.get_listing.side_effect = lambda key: cars[int(key)]
    filters = CarSearchFilters(
        brand="Mercedes-Benz",
        model="E-Class",
        color="black",
        interior_colors=["white"],
    )
    review = AsyncMock(
        side_effect=[
            ReviewedPhotos([b"cover"], verified_body_color=paint, verified_interior_color=seat)
            for paint, seat in [
                ("blue", "white"),
                ("black", "beige"),
                ("black", None),
                (None, "white"),
                ("black", "red"),
                ("black", "white"),
            ]
        ],
    )
    render = Mock(return_value=b"offer")
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda _: provider)
    monkeypatch.setattr(
        "app.services.leasing_workflow.extract_request",
        AsyncMock(return_value=filters),
    )
    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)
    monkeypatch.setattr("app.services.leasing_workflow.render_offer", render)
    diagnostics = OfferDiagnostics()
    offer = await prepare_offer(
        "Mercedes-Benz чёрный на белом",
        Settings(enabled_providers="drom"),
        Decimal(0),
        Decimal(0),
        diagnostics=diagnostics,
    )
    assert offer is not None and offer.listing_url == cars[5].source_url
    render.assert_called_once()
    assert review.await_count == 6
    assert "цвет салона — бежевый, в заявке — белый" in diagnostics.summary()
    assert "цвет кузова — синий, в заявке — чёрный" in diagnostics.summary()
    assert "не удалось подтвердить цвет салона" in diagnostics.summary()
    assert "не удалось подтвердить цвет кузова" in diagnostics.summary()
