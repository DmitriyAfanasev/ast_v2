"""Подбор с ответами каталога без обращения к сети, Codex и живым площадкам."""

import json
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from app.core.config import Settings
from app.domain.markup import Markup
from app.domain.schemas import CarListing, CarSearchFilters
from app.llm.modification_catalog import CodexModificationCatalog
from app.services import leasing_workflow as workflow
from app.services.leasing_selection import offer_search_attempts
from app.services.modification_review import ModificationDecision, ModificationReview


@pytest.fixture
def request_filters() -> CarSearchFilters:
    """Моделирует перестановку букв в заявке с известными параметрами двигателя."""
    return CarSearchFilters(
        brand="Volkswagen",
        model="Tiguan",
        modification="TIS",
        power_hp=Decimal(180),
        nominal_engine_volume_cm3=2000,
        year_from=2024,
        search_request="Контакт buyer@example.org",
    )


@pytest.fixture
def car() -> CarListing:
    """Возвращает подробную карточку с заводским обозначением в заголовке."""
    return CarListing(
        source="auto_ru",
        external_id="123",
        brand="Volkswagen",
        model="Tiguan",
        title="Volkswagen Tiguan 2.0 TSI",
        year=2024,
        power_hp=Decimal(180),
        engine_volume_cm3=1984,
        fuel_type="petrol",
        price=Decimal(3_000_000),
        currency="RUB",
        country="RU",
        equipment=["Климат-контроль"],
        photos=["https://example.org/1.jpg"],
    )


@pytest.fixture
def typo() -> ModificationDecision:
    """Описывает однозначное исправление по подтверждённой версии."""
    return ModificationDecision(
        index=0,
        verdict="typo",
        badge="TSI",
        catalog_fuels=["petrol"],
        drive_quote=None,
        transmission_quote=None,
        source="https://catalog.example.org/tiguan",
    )


@pytest.mark.usefixtures("offline_engine_catalog")
@pytest.mark.parametrize("changed", [False, True])
async def test_typo_rechecked_before_pdf(
    monkeypatch: pytest.MonkeyPatch,
    request_filters: CarSearchFilters,
    car: CarListing,
    typo: ModificationDecision,
    changed: bool,
) -> None:
    """При выпуске КП использует подтверждение только для неизменившейся версии машины."""
    client = AsyncMock()
    other = typo.model_copy(update={"verdict": "different", "badge": "TDI"})
    client.complete_structured.side_effect = [
        json.dumps({"decisions": [decision.model_dump()]}) for decision in (typo, other)
    ]
    provider = AsyncMock()
    provider.search.return_value = [car]
    fresh = car.model_copy(update={"title": "Volkswagen Tiguan 2.0 TDI"}) if changed else car
    provider.get_listing.side_effect = [car, fresh]
    monkeypatch.setattr(workflow, "prepare_reviewed_photos", AsyncMock(return_value=[b"photo"]))
    monkeypatch.setattr(workflow, "render_offer", lambda *_: b"pdf")
    offer = await workflow.prepare_offer(
        request_filters,
        Settings.model_construct(enabled_providers="auto_ru"),
        Decimal(0),
        Markup(Decimal(0)),
        provider_factory=lambda _: provider,
        modification_catalog=CodexModificationCatalog(client),
    )
    if changed:
        assert offer is None
    else:
        assert offer and offer.pdf == b"pdf"
    assert client.complete_structured.await_count == (2 if changed else 1)
    assert "buyer@example.org" not in str(client.complete_structured.await_args_list)


async def test_only_confirmed_catalog_matches_pass(
    request_filters: CarSearchFilters,
    car: CarListing,
    typo: ModificationDecision,
) -> None:
    """Различает синонимы, опечатки и несовпадения, не перенося решение на соседнюю машину."""
    client = AsyncMock()
    review = ModificationReview(request_filters, CodexModificationCatalog(client))
    exact = car.model_copy(update={"title": "Tiguan TIS"})
    wrong = car.model_copy(update={"power_hp": Decimal(200)})
    assert await review.rejections([exact, wrong], request_filters) == [[], ["modification"]]
    client.complete_structured.assert_not_awaited()

    labels = ["TSI", "Turbo", "TDI", "Sport", "Unknown", "Missing", "Duplicate"]
    listings = [car.model_copy(update={"title": label}) for label in labels]
    answers = [
        typo.model_copy(update={"index": 1, "verdict": "alias", "badge": "Turbo"}),
        typo,
        typo.model_copy(update={"index": 2, "verdict": "different", "badge": "TDI"}),
        typo.model_copy(update={"index": 3, "verdict": "uncertain", "badge": "Sport"}),
        typo.model_copy(update={"index": 4, "source": None, "badge": "Unknown"}),
        typo.model_copy(update={"index": 5, "badge": "Invented"}),
        typo.model_copy(update={"index": 6, "badge": "Duplicate"}),
        typo.model_copy(update={"index": 6, "badge": "Duplicate"}),
    ]
    client.complete_structured.return_value = json.dumps(
        {"decisions": [decision.model_dump() for decision in answers]},
    )
    reasons = await review.rejections(listings, request_filters)
    assert reasons == [[], []] + [["modification"]] * 5


async def test_typo_review_uses_current_model_year(
    request_filters: CarSearchFilters,
    car: CarListing,
    typo: ModificationDecision,
) -> None:
    """Передаёт каталогу модельный год текущей попытки отдельно от года выпуска."""
    original = request_filters.model_copy(update={"year_from": None, "model_year": 2026})
    listing = car.model_copy(
        update={"extra": {"attributes": {"Модельный год": "2025"}}},
    )
    catalog = AsyncMock()
    catalog.compare.return_value = [typo]
    review = ModificationReview(original, catalog)
    expanded = next(stage for stage in offer_search_attempts(original) if stage.model_year == 2025)
    assert "model_year" in (await review.rejections([listing], original))[0]
    catalog.compare.assert_not_awaited()

    assert await review.rejections([listing], expanded) == [[]]
    (case,) = catalog.compare.await_args.args[0]
    assert case.production_year == listing.year
    assert case.model_year == 2025


@pytest.mark.parametrize("failure", [TimeoutError(), "invalid", '{"decisions":[]}'])
async def test_uncertain_catalog_keeps_strict_filter(
    request_filters: CarSearchFilters,
    car: CarListing,
    failure: TimeoutError | str,
) -> None:
    """Не разрешает замену при сбое каталога и не теряет точное совпадение в той же партии."""
    client = AsyncMock()
    client.complete_structured.side_effect = [failure]
    review = ModificationReview(request_filters, CodexModificationCatalog(client))
    exact = car.model_copy(update={"title": "Tiguan TIS"})
    assert await review.rejections([car, exact], request_filters) == [["modification"], []]
