from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs

import httpx
import pytest
from app.core.config import Settings
from app.domain.markup import Markup
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.search.attempts import offer_search_attempts
from app.offers.search.mileage import apply_mileage_default
from app.offers.selection.ranking import score_listing
from app.providers.auto_ru import AutoRuProvider
from app.providers.drom import DromProvider
from app.services.offer_workflow import prepare_offer


@pytest.mark.parametrize(
    "mileage,condition,eligible",
    [
        (0, "new", True),
        (15, "used", True),
        (100, "used", True),
        (100, None, True),
        (10_000, "new", True),
        (10_001, "used", False),
        (None, "new", True),
        (None, "used", True),
        (None, None, True),
    ],
)
def test_new_condition_accepts_at_most_10000_km(mileage, condition, eligible):
    listing = CarListing(
        source="test",
        external_id="1",
        brand="Audi",
        model="A8",
        price=100,
        year=datetime.now().year,
        currency="RUB",
        country="RU",
        mileage_km=mileage,
        extra={"vehicle_condition": condition},
    )
    request = CarSearchFilters(brand="Audi", model="A8", vehicle_condition="new")
    filters = list(offer_search_attempts(request))[-1]
    assert (score_listing(listing, filters) is not None) is eligible


@pytest.mark.parametrize(
    ("requested", "limit"), [(0, 0), (15, 15), (20_000, 20_000), (None, 10_000)],
)
def test_explicit_tighter_mileage_limit_is_preserved(requested: int | None, limit: int) -> None:
    """Расширение периода, года и цвета не снимает верхнюю границу пробега."""
    filters = CarSearchFilters(
        brand="Audi", model="A8", year_from=2025, color="black", max_mileage_km=requested,
    )
    attempts = list(offer_search_attempts(filters))
    assert max(step.max_mileage_km for step in attempts) == limit


@pytest.mark.parametrize(
    "phrase", ["до 60т пробег", "пробег до 60 тыс. км", "с пробегом до 60 000 км"],
)
def test_explicit_mileage_from_first_attempt(phrase: str) -> None:
    """Лимит клиента сохраняется с первой попытки и при изменении года или цвета."""
    filters = CarSearchFilters(
        brand="Mercedes-Benz", model="GLE Coupe", year_from=2026, color="black",
        search_request=phrase,
    )
    attempts = list(offer_search_attempts(apply_mileage_default(filters)))
    assert {attempt.max_mileage_km for attempt in attempts} == {60_000}


@pytest.mark.parametrize(
    ("provider", "mileage", "no_damage", "in_stock", "expected"),
    [
        (AutoRuProvider, 100, False, False, {"km_age_to": "100"}),
        (DromProvider, 100, False, False, {"maxprobeg": "100"}),
        (DromProvider, None, True, False, {"damaged": "2"}),
        (DromProvider, None, False, True, {"whereabouts[]": "0", "unsold": "1"}),
        (
            AutoRuProvider,
            10_000,
            True,
            True,
            {"km_age_to": "10000", "resolution_filter": "is_accidents_ok", "in_stock": "IN_STOCK"},
        ),
        (
            DromProvider,
            10_000,
            True,
            True,
            {"maxprobeg": "10000", "damaged": "2", "whereabouts[]": "0", "unsold": "1"},
        ),
    ],
)
async def test_marketplace_keeps_filters_for_exact_year(
    provider: type[AutoRuProvider] | type[DromProvider],
    mileage: int | None,
    no_damage: bool,
    in_stock: bool,
    expected: dict[str, str],
) -> None:
    """Проверяет обе границы года и выбранные фильтры в запросе к площадке."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Сохраняет запрос и отдаёт пустую выдачу площадки."""
        requests.append(request)
        message = (
            "Ничего не найдено"
            if provider is AutoRuProvider
            else "К сожалению, по заданным условиям не найдено ни одного объявления."
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=f"<h2>{message}</h2>",
        )

    filters = CarSearchFilters(
        year_from=2026,
        year_to=2026,
        search_max_mileage_km=mileage,
        search_no_damage=no_damage,
        search_in_stock=in_stock,
    )
    await provider(transport=httpx.MockTransport(handler)).search(filters)
    query = parse_qs(requests[-1].url.query.decode())
    lower, upper = (
        ("year_from", "year_to") if provider is AutoRuProvider else ("minyear", "maxyear")
    )
    assert query[lower] == query[upper] == ["2026"]
    for key, value in expected.items():
        assert query[key] == [value]


@pytest.mark.usefixtures("offline_engine_catalog")
async def test_empty_fortuner_search_expands_auto_ru_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверяет границы годов, пробега и периода в реальных запросах адаптера без сети."""
    requests: list[httpx.Request] = []

    def empty_page(request: httpx.Request) -> httpx.Response:
        """Возвращает пустую выдачу Авто.ру без перехода к живому сайту."""
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text="<h2>Ничего не найдено</h2>",
        )

    # Снятие пожелания по салону не меняет URL и не требует ещё одного запроса.
    filters = CarSearchFilters(
        brand="Toyota", model="Fortuner", year_from=2026, interior_colors=["white"],
    )
    monkeypatch.setattr(
        "app.services.offer_workflow.extract_request",
        AsyncMock(return_value=filters),
    )
    monkeypatch.setattr(
        "app.services.offer_workflow.get_provider",
        lambda _: AutoRuProvider(transport=httpx.MockTransport(empty_page)),
    )
    offer = await prepare_offer(
        "Toyota Fortuner 2026",
        Settings(enabled_providers="auto_ru"),
        Decimal(0),
        Markup(Decimal(0), Decimal(0)),
    )

    assert offer is None
    queries = [request.url.params for request in requests]
    assert all(request.url.path.endswith("/cars/toyota/fortuner/all/") for request in requests)
    assert all(q["in_stock"] == "IN_STOCK" and q["with_discount"] == "false" for q in queries)
    assert [(q["year_from"], q["km_age_to"], q["top_days"]) for q in queries] == [
        ("2026", "1000", "30"),
        ("2026", "10000", "30"),
        ("2024", "1000", "30"),
        ("2024", "10000", "30"),
    ]


@pytest.mark.usefixtures("offline_engine_catalog")
@pytest.mark.parametrize(
    ("initial", "mileage"), [(100, 100), (None, None), (100, None), (None, 100)],
)
async def test_workflow_marks_new_only_for_known_low_mileage(
    monkeypatch: pytest.MonkeyPatch,
    initial: int | None,
    mileage: int | None,
) -> None:
    """Допускает обе машины, но помечает новой только машину с подтверждённым малым пробегом."""
    filters = CarSearchFilters(brand="Audi", model="A8", vehicle_condition="new")
    listing = CarListing(
        source="auto_ru",
        external_id="1",
        brand="Audi",
        model="A8",
        price=100,
        year=datetime.now().year,
        currency="RUB",
        country="RU",
        mileage_km=mileage,
        photos=["https://example.com/a.jpg"],
        equipment=["Климат-контроль"],
        extra={"vehicle_condition": "used"} if mileage is not None else {},
    )
    provider = AsyncMock()
    summary = listing.model_copy(update={"mileage_km": initial})
    provider.search.return_value = [summary]
    provider.get_listing.side_effect = [summary, listing]
    render = Mock(return_value=b"pdf")
    monkeypatch.setattr(
        "app.services.offer_workflow.extract_request",
        AsyncMock(return_value=filters),
    )
    monkeypatch.setattr("app.services.offer_workflow.get_provider", lambda name: provider)
    monkeypatch.setattr(
        "app.services.offer_workflow.prepare_reviewed_photos",
        AsyncMock(return_value=[b"photo"]),
    )
    monkeypatch.setattr("app.services.offer_workflow.render_offer", render)
    offer = await prepare_offer(
        "Новая Audi A8",
        Settings(enabled_providers="auto_ru"),
        Decimal(".22"),
        Markup(Decimal(0), Decimal(0)),
    )

    assert offer is not None and offer.pdf == b"pdf"
    query = provider.search.await_args.args[0]
    assert query.vehicle_condition is None and query.search_max_mileage_km == 1_000
    chosen = render.call_args.args[0].listing
    assert chosen.mileage_km == mileage
    if mileage is None:
        assert "considered_new_by_mileage" not in chosen.extra
    else:
        assert chosen.extra["vehicle_condition"] == "used"
        assert chosen.extra["considered_new_by_mileage"] is True
