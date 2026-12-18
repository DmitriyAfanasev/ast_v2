import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from app.core.config import Settings
from app.core.logging import JsonFormatter, log_context
from app.documents import offer
from app.documents.offer import (
    display_model,
    display_vehicle,
    hero_trim,
    proposal_features,
    proposal_photos,
    render_offer,
)
from app.domain.photo_colors import PhotoColorRequirements
from app.domain.schemas import CarListing, CarSearchFilters
from app.mail.worker import poll_with_retry_delay
from app.parsers.auto_ru import parse_auto_ru_html
from app.providers.base import Provider as MarketplaceProvider
from app.providers.base import ProviderAccessRestricted, ProviderUnavailable
from app.providers.model_routes import catalog_search_path
from app.services.leasing_selection import LeasingCandidate, VatStatus
from app.services.leasing_workflow import (
    NoPreparedOffer,
    OfferPreparationError,
    PreparedOffer,
    _analysis_batches,
    _eligible_candidates,
    _excluded_location,
    _prioritize_details,
    _search_marketplaces,
    prepare_offer,
    prioritize_search_results,
)
from app.services.offer_diagnostics import OfferDiagnostics
from app.services.photo_review import ReviewedPhotos
from PIL import Image
from pypdf import PdfReader

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


@pytest.mark.parametrize(
    ("city", "excluded"),
    [
        ("Чечня", True),
        ("Грозный", True),
        ("ДОНЕЦК", True),
        ("Луганск", True),
        ("г. Владикавказ", True),
        ("Дагестан", True),
        ("Махачкала", True),
        ("Москва", False),
        (None, False),
    ],
)
def test_excluded_locations(city: str | None, excluded: bool) -> None:
    """Исключает заданные места без отбрасывания неизвестного города."""
    listing = CarListing(
        source="drom",
        external_id="1",
        brand="BMW",
        model="X3",
        price=1,
        currency="RUB",
        country="RU",
        city=city,
    )
    assert _excluded_location(listing) is excluded


def test_excluded_location_before_loading_and_analysis() -> None:
    """Не расходует лимиты загрузки и анализа на исключённые местоположения."""
    listing = CarListing(
        source="drom",
        external_id="1",
        brand="BMW",
        model="X3",
        price=1,
        currency="RUB",
        country="RU",
        city="Грозный",
    )
    allowed = listing.model_copy(update={"external_id": "2", "city": "Москва"})
    diagnostics = OfferDiagnostics()
    assert _prioritize_details(
        {"drom": (None, [listing, allowed])}, CarSearchFilters(), diagnostics
    ) == [
        (None, allowed),
    ]
    assert next(_analysis_batches([listing, allowed], CarSearchFilters(), Decimal(0), Decimal(0)))[0] == [
        allowed,
    ]


async def test_provider_failure_logs_safe_reason_and_cause(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Диагностика сохраняет причину без текста исключения и данных письма."""

    def failing_provider(name: str) -> MarketplaceProvider:
        """Имитирует сбой источника с конфиденциальной первопричиной."""
        try:
            raise ValueError("secret from provider")
        except ValueError as exc:
            raise ProviderUnavailable("Не удалось разобрать страницу Auto.ru") from exc

    with caplog.at_level(logging.WARNING), log_context(mail_uid=315):
        with pytest.raises(OfferPreparationError):
            await _search_marketplaces(
                ["auto_ru"],
                CarSearchFilters(),
                None,
                provider_factory=failing_provider,
            )
        record = next(record for record in caplog.records if "exceptions=" in record.getMessage())
        formatted = JsonFormatter("leasing").format(record)
    payload = json.loads(formatted)
    assert payload["mail_uid"] == 315
    assert "reason=load_or_parse_failed" in payload["message"]
    assert "ProviderUnavailable -> ValueError" in payload["message"]
    assert "secret from provider" not in formatted


@pytest.mark.parametrize(("known_in_search", "fetches"), [(True, []), (False, ["1"])])
async def test_offer_skips_excluded_seller(
    monkeypatch: pytest.MonkeyPatch,
    known_in_search: bool,
    fetches: list[str],
) -> None:
    """Исключает продавца по данным выдачи или карточки до анализа объявления."""
    listing = CarListing(
        source="auto_ru",
        external_id="1",
        brand="BMW",
        model="X3",
        price=4_000_000,
        currency="RUB",
        country="RU",
    )
    detail = listing.model_copy(update={"extra": {"seller_organization": "  ТЕСТ   Авто "}})
    fetched: list[str] = []

    class Marketplace:
        """Возвращает одну карточку с поэтапным уточнением продавца."""

        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            """Возвращает выдачу с известным или неизвестным продавцом."""
            return [detail if known_in_search else listing]

        async def get_listing(self, external_id: str) -> CarListing:
            """Уточняет название организации на странице объявления."""
            fetched.append(external_id)
            return detail

    async def extract(request: str, settings: Settings) -> CarSearchFilters:
        """Имитирует извлечение параметров BMW X3 из письма."""
        return CarSearchFilters(brand="BMW", model="X3")

    monkeypatch.setattr("app.services.leasing_workflow._extract_filters", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda _: Marketplace())
    diagnostics = OfferDiagnostics()
    result = await prepare_offer(
        "Заявка на BMW X3",
        Settings(enabled_providers="auto_ru"),
        Decimal(0),
        Decimal(0),
        excluded_sellers=frozenset({"тест авто"}),
        diagnostics=diagnostics,
    )
    assert result is None
    assert fetched == fetches
    assert "Организация продавца исключена из подбора." in diagnostics.summary()


@pytest.mark.parametrize(("model", "modification"), [("RX350", None), ("RX", "350")])
async def test_lexus_variant_reaches_each_marketplace(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    modification: str | None,
) -> None:
    """Сохраняет индекс Lexus из заявки при выборе выдачи на обеих площадках."""
    auto_ru = AsyncMock()
    drom = AsyncMock()
    providers = {"auto_ru": auto_ru, "drom": drom}
    for provider in providers.values():
        provider.search.return_value = []
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", providers.__getitem__)
    filters = CarSearchFilters(brand="Lexus", model=model, modification=modification)
    await _search_marketplaces(list(providers), filters, None)

    auto_filters = auto_ru.search.await_args.args[0]
    drom_filters = drom.search.await_args.args[0]
    assert catalog_search_path(auto_filters, "auto_ru") == "lexus/rx-350"
    assert catalog_search_path(drom_filters, "drom") == "lexus/rx350"
    drom.search.assert_awaited_once()


@pytest.mark.asyncio
async def test_mercedes_g63_amg_variant_reaches_marketplaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Передаёт AMG-модификацию G-Class и выбирает AMG-раздел Auto.ru."""
    auto_ru = AsyncMock()
    drom = AsyncMock()
    providers = {"auto_ru": auto_ru, "drom": drom}
    for provider in providers.values():
        provider.search.return_value = []
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", providers.__getitem__)
    filters = CarSearchFilters(brand="Mercedes-Benz", model="G", modification="G 63 AMG")
    await _search_marketplaces(list(providers), filters, None)

    auto_filters = auto_ru.search.await_args.args[0]
    drom_filters = drom.search.await_args.args[0]
    assert auto_filters.modification == "G 63 AMG"
    assert catalog_search_path(auto_filters, "auto_ru") == "mercedes/g_klasse_amg"
    assert catalog_search_path(drom_filters, "drom") == "mercedes-benz/g-class"


def test_city_rejections_show_actual_city_or_missing_city() -> None:
    """Показывает в истории город карточки или причину отсутствия подтверждения."""
    listing = CarListing(
        source="drom",
        external_id="1",
        brand="Volkswagen",
        model="Teramont Pro",
        price=6_000_000,
        currency="RUB",
        country="RU",
        city="Мытищи",
    )
    missing_city = listing.model_copy(update={"external_id": "2", "city": None})
    matching = listing.model_copy(update={"external_id": "3", "city": "Санкт-Петербург"})
    diagnostics = OfferDiagnostics()
    candidates = _eligible_candidates(
        [listing, missing_city, matching],
        CarSearchFilters(city="Москва или СПб"),
        Decimal("0.22"),
        Decimal(0),
        diagnostics,
    )
    assert [candidate.listing.external_id for candidate in candidates] == ["3"]
    assert "в объявлении указан город «Мытищи», в заявке «Москва или СПб»" in diagnostics.summary()
    assert "в объявлении не указан город (в заявке «Москва или СПб»)" in diagnostics.summary()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("interior_text", "photo_color", "selected"),
    [
        ("Салон: бежевый", "beige", 5),
        ("Салон: бежевый", None, None),
        ("Салон: бежевый", "red", None),
        ("", "beige", 5),
        ("", "red", None),
        ("", None, 6),
        ("Салон: красный", "beige", None),
    ],
)
async def test_offer_checks_next_batch_and_verifies_interior(
    monkeypatch: pytest.MonkeyPatch,
    interior_text: str,
    photo_color: str | None,
    selected: int | None,
) -> None:
    """Готовит КП по шестой карточке только с разрешённым цветом салона."""
    listings = [
        CarListing(
            source="auto_ru",
            external_id=str(index),
            brand="Porsche",
            model="Cayenne",
            year=2025,
            price=10_000_000 + index,
            currency="RUB",
            country="RU",
            description_original=interior_text if index == 5 else "Цена с НДС\nСалон: чёрный",
            equipment=["Подогрев сидений"],
            source_url=f"https://example.com/{index}",
            photos=["https://example.com/photo.jpg"] if index == 5 else [],
        )
        for index in range(6)
    ]
    if selected == 6:
        listings.append(
            listings[5].model_copy(
                update={
                    "external_id": "6",
                    "source_url": "https://example.com/6",
                    "description_original": "Салон: бежевый",
                    "photos": ["https://example.com/6.jpg"],
                }
            )
        )

    class Provider:
        """Возвращает найденные карточки как источник Codex."""

        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            """Возвращает шесть карточек в порядке цены."""
            assert filters.search_in_stock and filters.search_no_damage
            return listings[:6]

        async def search_additional(self, filters: CarSearchFilters) -> list[CarListing]:
            """Возвращает седьмую карточку после исчерпания исходной выдачи."""
            assert filters.search_in_stock and filters.search_no_damage
            return listings[6:]

        async def get_listing(self, listing_id: str) -> CarListing:
            """Возвращает карточку по идентификатору."""
            return listings[int(listing_id)]

    async def extract(text: str, client: object) -> CarSearchFilters:
        """Задаёт обязательные условия сделки и цвета салона."""
        return CarSearchFilters(
            brand="Porsche",
            model="Cayenne",
            year_from=2025,
            vat_required=True,
            excluded_interior_colors=["black", "red"],
        )

    async def analyze(listing: CarListing, client: object) -> tuple[CarListing, VatStatus]:
        """Возвращает сведения карточки без вызова модели."""
        return listing, VatStatus.INCLUDED

    async def review(
        urls: list[str],
        client: object,
        *,
        colors: PhotoColorRequirements,
    ) -> ReviewedPhotos:
        """Возвращает обложку и результат проверки обивки на снимках."""
        assert colors.interior.excluded == ("black", "red")
        if urls == ["https://example.com/6.jpg"]:
            return ReviewedPhotos([b"photo"], verified_interior_color="beige")
        assert urls == ["https://example.com/photo.jpg"]
        return ReviewedPhotos([b"photo"], verified_interior_color=photo_color)

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda name: Provider())
    monkeypatch.setattr("app.services.leasing_workflow.analyze_listing", analyze)
    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)
    monkeypatch.setattr(
        "app.services.leasing_workflow.render_offer",
        lambda candidate, total, images: str(total).encode(),
    )
    diagnostics = OfferDiagnostics()
    result = await prepare_offer(
        "Заявка на Porsche",
        Settings(enabled_providers="codex"),
        Decimal("0.22"),
        Decimal(0),
        diagnostics=diagnostics,
    )
    if selected is not None:
        assert result is not None
        assert result.listing_url == f"https://example.com/{selected}"
        assert result.pdf == b"12200006.10"
    else:
        assert result is None
    if photo_color == "red":
        assert "Авто.ру № 5" in diagnostics.summary()
        assert "По фотографиям салон запрещённого цвета (красный)." in diagnostics.summary()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (TimeoutError("internal detail"), "не ответила вовремя"),
        (ProviderAccessRestricted("internal detail"), "площадка ограничила доступ"),
        (ProviderUnavailable("internal detail"), "ошибка поиска на площадке"),
    ],
)
async def test_provider_search_failure_has_safe_reason(monkeypatch, failure, reason):
    async def extract(text, client):
        return CarSearchFilters(brand="Porsche", model="Panamera")

    class Provider:
        async def search(self, filters):
            raise failure

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda _: Provider())
    with pytest.raises(OfferPreparationError, match=rf"Auto.ru.*{reason}") as error:
        await prepare_offer("text", Settings(enabled_providers="auto_ru"), Decimal(0), Decimal(0))
    assert "internal detail" not in str(error.value)


def test_offer_renders_exact_manual_price_without_seller_vat():
    listing = CarListing(
        source="drom",
        external_id="1",
        brand="Audi",
        model="A5",
        price=1000000,
        currency="RUB",
        country="RU",
    )
    pdf = render_offer(
        LeasingCandidate(listing, VatStatus.EXCLUDED, Decimal(0)),
        Decimal("6212345.57"),
        [sample_photo()],
        fixed_price=True,
    )
    cover = " ".join(PdfReader(BytesIO(pdf)).pages[0].extract_text().split())
    assert "6 212 345,57 ₽" in cover
    assert "предварительная" in cover.casefold()
    assert "предварительная цена" not in cover.casefold()
    assert "НДС" not in cover


def sample_photo() -> bytes:
    image = BytesIO()
    Image.new("RGB", (40, 40), "red").save(image, "JPEG")
    return image.getvalue()


@pytest.mark.asyncio
async def test_transient_poll_failure_retries_then_resets(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    async def fake_poll(*args: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise OSError("TLS interrupted")

    monkeypatch.setattr("app.mail.worker.poll", fake_poll)
    assert await poll_with_retry_delay(None, None, None, 0, 60, None, 1) == (1, 30)
    assert await poll_with_retry_delay(None, None, None, 1, 60, None, 1) == (2, 60)
    assert await poll_with_retry_delay(None, None, None, 2, 60, None, 1) == (0, 60)
    assert await poll_with_retry_delay(None, None, None, 0, 45, None, 1) == (0, 45)


def test_offer_uses_listing_photos(monkeypatch: pytest.MonkeyPatch) -> None:
    image = BytesIO()
    Image.new("RGB", (40, 40), "red").save(image, "JPEG")
    calls = []

    def photo(urls: list[str]) -> bytes:
        calls.extend(urls)
        return image.getvalue()

    monkeypatch.setattr(offer, "proposal_photo", photo)
    listing = CarListing(
        source="test",
        external_id="1",
        brand="Audi",
        model="A5",
        price=1000000,
        currency="RUB",
        country="RU",
        mileage_km=54,
        photos=["https://example.com/one.jpg", "https://example.com/two.jpg"],
    )
    pdf = render_offer(
        LeasingCandidate(listing, VatStatus.UNKNOWN, Decimal(0)),
        Decimal(1420000),
        proposal_photos(listing.photos),
    )
    assert len(calls) == 2
    assert len(PdfReader(BytesIO(pdf)).pages[0].images) >= 2


def test_photo_order_fills_failed_slots_with_available_photos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.documents.offer.proposal_photo",
        lambda urls: None if urls[0] in {"0", "2"} else urls[0].encode(),
    )
    assert proposal_photos([str(i) for i in range(8)]) == [
        b"1",
        b"3",
        b"4",
        b"5",
        b"6",
        b"7",
    ]


def test_complete_match_after_first_thirty_is_prioritized_without_dropping_unknowns() -> None:
    filters = CarSearchFilters(brand="Ford", model="Ranger", color="black", power_hp=250)
    base = dict(
        source="auto_ru", brand="Ford", model="Ranger", price=1, currency="RUB", country="RU"
    )
    listings = [
        CarListing(external_id=str(i), color="orange", power_hp=243, **base) for i in range(31)
    ]
    listings.append(CarListing(external_id="partial", color=None, power_hp=250, **base))
    listings.append(CarListing(external_id="match", color="black", power_hp=250, **base))
    ranked = prioritize_search_results(listings, filters)
    assert ranked[0].external_id == "match"
    assert [item.external_id for item in ranked[1:]] == [item.external_id for item in listings[:-1]]


def test_requested_trim_is_checked_before_cheaper_incomplete_summaries() -> None:
    filters = CarSearchFilters(
        brand="Lexus", model="RX300", modification="Black Edition", color="black"
    )
    base = dict(source="drom", brand="Lexus", model="RX300", currency="RUB", country="RU")
    listings = [
        CarListing(external_id="cheap", price=100, **base),
        CarListing(
            external_id="trim",
            price=200,
            extra={"equipment_display": "2.0 AT Black Edition"},
            **base,
        ),
    ]
    assert prioritize_search_results(listings, filters)[0].external_id == "trim"


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_cheapest", [False, True, "all"])
async def test_prepare_offer_selects_cheapest_across_all_candidates(
    monkeypatch: pytest.MonkeyPatch,
    missing_cheapest: bool | str,
) -> None:
    analyzed = []

    async def extract(text: str, client: object) -> CarSearchFilters:
        return CarSearchFilters(brand="Audi", model="A8", max_mileage_km=10000, color="black")

    class Provider:
        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            return [
                CarListing(
                    source="test",
                    external_id=str(i),
                    source_url=f"https://example.com/{i}",
                    brand="Audi",
                    model="A8",
                    mileage_km=5000,
                    price=900_000 if i == 5 else 1_000_000 + i * 1000,
                    currency="RUB",
                    country="RU",
                    color="black",
                    year=datetime.now().year,
                    engine_volume_cm3=2000,
                    power_hp=200,
                    fuel_type="petrol",
                    transmission="automatic",
                    description_original="Мощность 200 л.с.",
                    photos=[f"https://example.com/{i}/{n}.jpg" for n in range(4)],
                    equipment=["a", "b", "c"],
                )
                for i in range(6)
            ]

        async def get_listing(self, listing_id: str) -> CarListing:
            return (await self.search(CarSearchFilters()))[int(listing_id)]

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda name: Provider())

    async def analyze(listing, client):
        analyzed.append(listing.external_id)
        if listing.external_id == "0":
            raise RuntimeError("agent unavailable")
        return listing, VatStatus.UNKNOWN

    monkeypatch.setattr("app.services.leasing_workflow.analyze_listing", analyze)

    async def review(
        urls: list[str],
        client: object,
        *,
        colors: PhotoColorRequirements | None = None,
    ) -> ReviewedPhotos:
        """Подтверждает кузов, сохраняя проверку резервной обложки."""
        if colors is not None:
            assert colors.body.allowed == ("black",)
        if missing_cheapest == "all" or (missing_cheapest and "/5/" in urls[0]):
            return ReviewedPhotos([None, b"gallery"], verified_body_color="black")
        return ReviewedPhotos([b"fake"], verified_body_color="black")

    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)

    monkeypatch.setattr(
        "app.services.leasing_workflow.render_offer",
        lambda candidate, total, images: f"{total}".encode(),
    )

    async def run():
        return await prepare_offer(
            "Audi A8",
            Settings(
                llm_api_key="test",
                llm_base_url="https://api.openai.com/v1",
                enabled_providers="auto_ru",
            ),
            Decimal("0.22"),
            Decimal(200000),
        )

    if missing_cheapest == "all":
        with pytest.raises(RuntimeError, match="проверенным основным фото"):
            await run()
        return
    pdf = await run()
    assert len(analyzed) == 5
    assert pdf is not None
    assert pdf.pdf == (b"1464000.00" if missing_cheapest else b"1342000.00")
    assert pdf.listing_url == (
        "https://example.com/0" if missing_cheapest else "https://example.com/5"
    )


@pytest.mark.asyncio
async def test_shortlist_uses_five_cheapest_across_sources_and_ignores_recency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """В пределах периода сравнивает пятёрки площадок по цене независимо от свежести."""
    now = datetime.now(UTC)
    analyzed = []

    async def extract(text, client):
        return CarSearchFilters(brand="Audi", model="A8", vehicle_condition="new")

    class Provider:
        def __init__(self, source):
            self.source = source

        async def search(self, filters):
            assert (
                filters.vehicle_condition is None
                and filters.search_max_mileage_km == 1_000
                and filters.sort_by_price
            )
            # Interleave prices so both sources appear among the five cheapest.
            base = 100 if self.source == "auto_ru" else 101
            return [
                CarListing(
                    source=self.source,
                    external_id=str(i),
                    brand="Audi",
                    model="A8",
                    year=now.year,
                    price=base + i * 2,
                    currency="RUB",
                    country="RU",
                    description_original="Авто",
                    # The most expensive Drom listing is the newest.
                    published_at=now
                    - timedelta(days=1 if self.source == "drom" and i == 5 else 12),
                    photos=["https://example.com/a.jpg"],
                    mileage_km=15,
                    equipment=["Климат-контроль"],
                    extra={"vehicle_condition": "new"},
                )
                for i in range(6)
            ]

        async def get_listing(self, listing_id):
            return (
                await self.search(
                    CarSearchFilters(sort_by_price=True, search_max_mileage_km=1_000),
                )
            )[int(listing_id)]

    async def analyze(listing, client):
        analyzed.append((listing.source, listing.external_id))
        return listing, VatStatus.UNKNOWN

    async def review(urls, client):
        return [b"photo"]

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", Provider)
    monkeypatch.setattr("app.services.leasing_workflow.analyze_listing", analyze)
    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)
    monkeypatch.setattr(
        "app.services.leasing_workflow.render_offer",
        lambda candidate, total, images: candidate.listing.source.encode(),
    )
    offer = await prepare_offer(
        "текст", Settings(enabled_providers="auto_ru,drom"), Decimal("0.22"), Decimal(0)
    )
    assert offer is not None and offer.pdf == b"auto_ru"
    assert len(analyzed) == 11  # five per source plus the selected listing refresh
    assert {source for source, _ in analyzed} == {"auto_ru", "drom"}
    assert ("drom", "5") not in analyzed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "mileage", "eligible"),
    [
        (None, 1_000, True),
        (None, 10_000, True),
        (None, 10_001, False),
        (15_000, 10_001, False),
        (100, 16, True),
        (100, 101, False),
        (0, 1, False),
    ],
)
async def test_new_car_mileage_limit(
    monkeypatch: pytest.MonkeyPatch,
    requested: int | None,
    mileage: int,
    eligible: bool,
) -> None:
    """Проверяет лимит по умолчанию и явный лимит, когда площадка вернула лишнюю машину."""

    async def extract(text: str, client: object) -> CarSearchFilters:
        """Возвращает параметры запроса с проверяемым лимитом в километрах."""
        return CarSearchFilters(
            brand="Audi",
            model="A8",
            year_from=2025,
            vehicle_condition="new",
            max_mileage_km=requested,
        )

    listing = CarListing(
        source="auto_ru",
        external_id="1",
        brand="Audi",
        model="A8",
        price=100,
        currency="RUB",
        country="RU",
        year=2025,
        mileage_km=None if mileage == 10_000 else mileage,
        description_original="Пробег 10 000 км" if mileage == 10_000 else "",
        photos=["https://example.com/a.jpg"],
        equipment=["Климат-контроль"],
        extra={"vehicle_condition": "new"},
    )

    provider = AsyncMock()
    provider.search.return_value = [listing]
    provider.get_listing.return_value = listing
    if mileage == 10_000:
        # Пробег из текста должен допустить машину при расширении лимита.
        analyzed = listing.model_copy(update={"mileage_km": mileage})
        monkeypatch.setattr(
            "app.services.leasing_workflow.analyze_listing",
            AsyncMock(return_value=(analyzed, VatStatus.UNKNOWN)),
        )

    async def review(urls: list[str], client: object) -> list[bytes]:
        """Возвращает проверенное фото без обращения к сети."""
        return [b"photo"]

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda name: provider)
    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)
    monkeypatch.setattr("app.services.leasing_workflow.render_offer", lambda *args: b"pdf")
    result = await prepare_offer(
        "текст",
        Settings(enabled_providers="auto_ru"),
        Decimal("0.22"),
        Decimal(0),
    )
    queries = [call.args[0] for call in provider.search.await_args_list]
    limit = min(10_000, requested) if requested is not None else 10_000
    assert queries[0].search_max_mileage_km == min(1_000, limit)
    assert all(query.search_max_mileage_km <= limit for query in queries)
    if mileage <= min(1_000, limit):
        assert len(queries) == 1
    else:
        assert queries[1].search_max_mileage_km == limit
        assert queries[1].search_recent_days == 30
    assert (result is not None) is eligible


@pytest.fixture
def fortuner() -> CarListing:
    """Возвращает базовый Fortuner 2026 года без запрошенной комплектации."""
    return CarListing(
        source="auto_ru",
        external_id="base",
        source_url="https://example.com/base",
        brand="Toyota",
        model="Fortuner",
        year=2026,
        price=12_000_000,
        currency="RUB",
        country="RU",
        published_at=datetime.now(UTC) - timedelta(days=5),
        mileage_km=700,
        color="blue",
        equipment=["Обогрев руля"],
        photos=["https://example.com/photo.jpg"],
        extra={"attributes": {"Комплектация": "Base"}},
    )


@pytest.mark.parametrize(
    ("match", "attempts"),
    [
        ("initial", 1),
        ("month", 2),
        ("alternative", 3),
        ("photo", 3),
        ("previous", 5),
        ("none", 5),
    ],
)
async def test_offer_expands_search_before_changing_year(
    monkeypatch: pytest.MonkeyPatch,
    fortuner: CarListing,
    match: str,
    attempts: int,
) -> None:
    """Ищет точную версию и дешёвую замену того же года до перехода к 2024–2025 годам."""
    filters = CarSearchFilters(
        brand="Toyota",
        model="Fortuner",
        year_from=2026,
        year_to=2026,
        trim="Luxury",
        color="black",
        interior_colors=["white"],
        preferred_body_colors=["black"],
        budget_rub=15_000_000,
    )
    now = datetime.now(UTC)

    def car(key: str, **changes: object) -> CarListing:
        """Создаёт вариант одной модели с собственной ссылкой."""
        return fortuner.model_copy(
            update={"external_id": key, "source_url": f"https://example.com/{key}", **changes},
        )

    exact = car(
        "exact",
        color="black",
        extra={"attributes": {"Комплектация": "Luxury"}},
        price=Decimal(14_000_000),
        published_at=now - timedelta(days=5 if match == "initial" else 21),
    )
    offers = [
        car("wrong-model", model="Camry"),
        car("wrong-brand", brand="BMW"),
        car("old", published_at=now - timedelta(days=31)),
        car("high-mileage", mileage_km=10_001),
        car("over-budget", price=Decimal(16_000_000)),
    ]
    if match in {"initial", "month", "alternative", "photo"}:
        offers.append(fortuner)
    if match in {"initial", "month", "photo"}:
        offers.append(exact)
    extra = [car("black", color="black", price=Decimal(12_010_000))]
    earlier = [
        car("2025", year=2025, mileage_km=2_000, price=Decimal(9_500_000)),
        car("2024", year=2024, mileage_km=8_000, price=Decimal(9_000_000)),
        car("2023", year=2023, mileage_km=500, price=Decimal(8_000_000)),
    ]
    by_id = {item.external_id: item for item in [*offers, *extra, *earlier]}

    async def search(query: CarSearchFilters) -> list[CarListing]:
        """Имитирует выпадение базовой версии из расширенной выдачи."""
        if query.year_from == 2024:
            return earlier if match == "previous" else []
        if query.trim is None:
            return extra if match == "alternative" else []
        return offers

    provider = AsyncMock()
    provider.search.side_effect = search
    provider.get_listing.side_effect = by_id.__getitem__
    monkeypatch.setattr(
        "app.services.leasing_workflow.extract_request",
        AsyncMock(return_value=filters),
    )
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda _: provider)
    monkeypatch.setattr(
        "app.services.leasing_workflow.prepare_reviewed_photos",
        AsyncMock(
            return_value=ReviewedPhotos(
                [b"cover"],
                verified_body_color="black",
                verified_interior_color="beige" if match == "photo" else "white",
            ),
        ),
    )
    monkeypatch.setattr("app.services.leasing_workflow.render_offer", lambda *args: b"pdf")
    offer = await prepare_offer(
        "Чёрная Toyota Fortuner Luxury 2026 на белом",
        Settings(enabled_providers="auto_ru"),
        Decimal(0),
        Decimal(0),
    )
    expected = {"initial": exact, "month": exact, "previous": earlier[1]}
    if match == "none":
        assert offer is None
    else:
        assert offer and offer.listing_url == expected.get(match, fortuner).source_url
    queries = [call.args[0] for call in provider.search.await_args_list]
    assert len(queries) == attempts
    if match == "alternative":
        assert not queries[-1].search_colors and not queries[-1].interior_colors
        assert not queries[-1].preferred_body_colors and not queries[-1].search_request
    if match == "previous":
        assert [(q.year_from, q.year_to, q.search_max_mileage_km) for q in queries[-2:]] == [
            (2024, 2025, 1_000),
            (2024, 2025, 10_000),
        ]


def test_offer_has_key_vehicle_fields_on_one_page() -> None:
    """Сохраняет характеристики автомобиля на обложке и пропускает приложение."""
    listing = CarListing(
        source="test",
        external_id="1",
        brand="BMW",
        model="X3",
        price=8990000,
        currency="RUB",
        country="RU",
        fuel_type="petrol",
        extra={
            "equipment_display": "Premium M Sport",
            "attributes": {"Кузов": "внедорожник", "Руль": "левый", "Привод": "полный"},
            "catalog_specs": {"Колёсная база": "2975 мм", "Клиренс": "214 мм"},
        },
    )
    pdf = render_offer(
        LeasingCandidate(listing, VatStatus.INCLUDED, Decimal(0)),
        Decimal(9190000),
        [sample_photo()],
    )
    pages = PdfReader(BytesIO(pdf)).pages
    assert len(pages) == 1
    cover = pages[0].extract_text()
    assert "Premium M Sport" in cover and "внедорожник" in cover
    assert "Привод Полный" in " ".join(cover.split())
    assert "Руль" not in cover and "левый" not in cover
    assert "Колёсная база" not in cover and "Клиренс" not in cover


def test_offer_features_city_new_condition_and_complete_equipment() -> None:
    listing = CarListing(
        source="test",
        external_id="1",
        brand="BMW",
        model="X3",
        price=8990000,
        currency="RUB",
        country="RU",
        city="Самара",
        fuel_type="petrol",
        equipment=["Диски R20", "Панорамная крыша", "Камера кругового обзора 360°"],
        extra={"vehicle_condition": "new", "attributes": {"Привод": "полный"}},
    )
    assert proposal_features(listing)[:2] == [
        "Панорамная крыша",
        "Камера кругового обзора 360°",
    ]
    pdf = render_offer(
        LeasingCandidate(listing, VatStatus.INCLUDED, Decimal(0)),
        Decimal(9190000),
        [sample_photo()],
    )
    pages = PdfReader(BytesIO(pdf)).pages
    assert len(pages) == 1
    cover = pages[0].extract_text()
    assert "САМАРА" in cover and "Новый" in cover and "Привод Полный" in " ".join(cover.split())
    assert "Диски R20" in cover and "Панорамная крыша" in cover
    assert "Автомобиль по данным объявления" not in " ".join(cover.split())


@pytest.mark.parametrize(
    "listed, inferred, expected",
    [
        ((None, None), ("black", "beige"), ("Чёрный", "Бежевый")),
        (("white", "коричневый"), ("black", "beige"), ("Белый", "Коричневый")),
        (("Не указано", "—"), (None, None), (None, None)),
    ],
)
def test_offer_uses_reported_or_photo_colors_and_omits_unknown_colors(listed, inferred, expected):
    listing = CarListing(
        source="test",
        external_id="1",
        brand="BMW",
        model="X3",
        price=100,
        currency="RUB",
        country="RU",
        fuel_type="petrol",
        color=listed[0],
        extra={"attributes": {"Цвет салона": listed[1]}},
    )
    photos = ReviewedPhotos([sample_photo()], body_color=inferred[0], interior_color=inferred[1])
    pdf = render_offer(
        LeasingCandidate(listing, VatStatus.UNKNOWN, Decimal(0)), Decimal(120), photos
    )
    cover = " ".join(PdfReader(BytesIO(pdf)).pages[0].extract_text().split())
    if expected[0]:
        assert expected[0].casefold() in cover.casefold()
        assert f"Цвет салона {expected[1]}" in cover
    else:
        assert "Цвет салона" not in cover
        assert "НЕ УКАЗАНО" not in cover
    assert "по фото" not in cover.casefold()


def test_offer_omits_unknown_trim_and_does_not_repeat_photos(monkeypatch) -> None:
    rendered_html = []
    html_class = offer.HTML

    def capture_html(*args, **kwargs):
        rendered_html.append(kwargs["string"])
        return html_class(*args, **kwargs)

    monkeypatch.setattr(offer, "HTML", capture_html)
    image = BytesIO()
    Image.new("RGB", (40, 40), "red").save(image, "JPEG")
    second = BytesIO()
    Image.new("RGB", (40, 40), "blue").save(second, "JPEG")
    listing = CarListing(
        source="drom",
        external_id="1",
        brand="BMW",
        model="X5",
        price=13950000,
        currency="RUB",
        country="RU",
        city="Екатеринбург",
        transmission="automatic",
        equipment=[
            "Панорамная стеклянная крыша с подсветкой Sky Lounge",
            "Автодоводчики дверей",
            "Камеры кругового обзора 360°, передние и задние парктроники",
            "Подогрев передних и задних сидений, обогрев руля и зеркал",
            "Внешний и внутренний спортивный пакет M Sport",
            "Вентиляция передних сидений",
            "Память положения сидений",
            "Адаптивные фары",
            "Проекционный дисплей",
            "Подогрев руля",
            "Электропривод багажника",
            "Ассистент движения по полосе",
            "Дополнительная опция для проверки переноса",
        ],
        extra={"attributes": {"Привод": "4WD"}},
    )
    pdf = render_offer(
        LeasingCandidate(listing, VatStatus.UNKNOWN, Decimal(0)),
        Decimal(14150000),
        [image.getvalue(), None, image.getvalue(), second.getvalue()],
    )
    pages = PdfReader(BytesIO(pdf)).pages
    assert len(pages) == 1
    cover = pages[0].extract_text()
    assert "РФЕКАТЕРИНБУРГ" in "".join(cover.split()) and "Город" not in cover
    assert "Комплектация" not in cover and "Не указана" not in cover
    assert "Фото недоступно" not in cover
    assert "Автодоводчики дверей" in cover and "Панорамная стеклянная крыша" in cover
    assert "Ассистент движения по полосе" in " ".join(cover.split())
    assert "Цена с НДС" in " ".join(cover.split())
    assert "Расчётная" not in cover
    assert "ПРЕДВАРИТЕЛЬНАЯ ЦЕНА" not in cover.upper()
    assert "НДС в объявлении не подтверждён" not in " ".join(cover.split())
    assert "НДС требует подтверждения" not in " ".join(cover.split())
    assert "Дополнительная опция для проверки переноса" in " ".join(cover.split())
    assert "Условия" not in cover and "Черновик" not in cover
    assert "Действительно до" not in cover and "1.0.0-rc3" not in cover
    assert rendered_html[0].count("<ul>") == 2
    assert 'class="why"' not in rendered_html[0] and 'class="note"' not in rendered_html[0]
    assert rendered_html[0].count('src="https://proposal.invalid/photo-0.jpg"') == 1
    assert rendered_html[0].count('src="https://proposal.invalid/photo-1.jpg"') == 1
    assert 'src="https://proposal.invalid/photo-2.jpg"' not in rendered_html[0]
    assert 'src="../assets/photo-placeholder.svg"' not in rendered_html[0]


def test_offer_rejects_missing_cover() -> None:
    listing = CarListing(
        source="drom",
        external_id="1",
        brand="BMW",
        model="X5",
        price=100,
        currency="RUB",
        country="RU",
    )
    with pytest.raises(ValueError, match="без основного фото"):
        render_offer(
            LeasingCandidate(listing, VatStatus.UNKNOWN, Decimal(0)),
            Decimal(100),
            [None, sample_photo()],
        )


@pytest.mark.asyncio
async def test_prepare_offer_logs_scores_and_rejection_reasons(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def extract(text: str, client: object) -> CarSearchFilters:
        return CarSearchFilters(brand="Audi", model="A8", color="black", budget_rub=302)

    class Provider:
        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            return [
                CarListing(
                    source="test",
                    external_id="wrong-color",
                    brand="Audi",
                    model="A8",
                    price=50,
                    currency="RUB",
                    country="RU",
                    year=datetime.now().year,
                    color="white",
                ),
                CarListing(
                    source="test",
                    external_id="over-budget",
                    brand="Audi",
                    model="A8",
                    price=200,
                    currency="RUB",
                    country="RU",
                    year=datetime.now().year,
                    color="black",
                ),
            ]

        async def get_listing(self, listing_id: str) -> CarListing:
            return next(
                item
                for item in await self.search(CarSearchFilters())
                if item.external_id == listing_id
            )

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda name: Provider())
    with caplog.at_level(logging.INFO, logger="app.services.leasing_workflow"):
        with pytest.raises(NoPreparedOffer, match="оснащение"):
            await prepare_offer(
                "Audi A8",
                Settings(enabled_providers="auto_ru"),
                Decimal("0.22"),
                Decimal(50),
            )
    assert "id=wrong-color" in caplog.text
    assert "rejected: ['color']" in caplog.text
    assert "id=over-budget" in caplog.text
    assert "score=0" in caplog.text
    assert "final_price=305.00 eligible=False" in caplog.text
    assert "budget=302" not in caplog.text


@pytest.mark.parametrize(
    ("enabled", "expected"),
    [
        ("encar,auto.ru,auto_ru,drom,mobile_de", ["auto_ru", "drom"]),
        ("drom,auto_ru,codex,avito,avito", ["drom", "auto_ru", "codex", "avito"]),
    ],
)
async def test_leasing_search_uses_only_configured_russian_providers(
    monkeypatch: pytest.MonkeyPatch,
    enabled: str,
    expected: list[str],
) -> None:
    """Передаёт город и обе границы года только выбранным площадкам без дублей."""
    filters = CarSearchFilters(
        brand="Porsche",
        model="Panamera",
        city="Москва или Самара",
        year_from=2026,
        year_to=2027,
    )
    providers = {name: AsyncMock() for name in expected}
    for provider in providers.values():
        provider.search.return_value = []
    calls: list[str] = []

    def provider_for(name: str) -> AsyncMock:
        """Записывает выбор площадки, включая обращения к отключённым источникам."""
        calls.append(name)
        return providers[name]

    extract = AsyncMock(return_value=filters)
    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", provider_for)
    result = await prepare_offer(
        "Porsche Panamera, 2026–2027, Москва или Самара",
        Settings(enabled_providers=enabled),
        Decimal("0.22"),
        Decimal(0),
    )

    assert result is None
    assert calls == expected * 4
    for name, provider in providers.items():
        queries = [call.args[0] for call in provider.search.await_args_list]
        assert all(query.countries == ["RU"] for query in queries), name
        assert all(query.city == "Москва или Самара" for query in queries), name
        assert [(query.year_from, query.year_to) for query in queries] == [
            (2026, 2027),
            (2026, 2027),
            (2024, 2025),
            (2024, 2025),
        ], name


async def test_offer_checks_next_model_year_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Доходит до шестой карточки G8 и указывает причину отсева предыдущего поколения."""
    candidate = CarListing(
        source="auto_ru",
        external_id="1161195737-1b016d17",
        brand="Audi",
        model="Q7",
        title="Audi Q7 III (G8)",
        year=None,
        price=18990000,
        currency="RUB",
        country="RU",
        fuel_type="diesel",
        equipment=["Подогрев сидений"],
        source_url="https://auto.ru/cars/new/group/audi/q7/25061067/25067721/1161195737-1b016d17/",
        extra={"engine_volume_display": "3,0 л", "vehicle_condition": "new"},
    )
    listings = [
        candidate.model_copy(
            update={
                "external_id": str(index),
                "year": 2026,
                "price": Decimal(18600000 + index),
                "equipment": [],
                "source_url": None,
            }
        )
        for index in range(5)
    ]
    previous = listings[0].model_copy(
        update={"external_id": "previous", "title": "Audi Q7 II (4M)", "price": Decimal(13980000)}
    )
    listings.extend([previous, candidate])

    class Provider:
        """Возвращает объявления с обоими поколениями и разной полнотой данных."""

        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            """Проверяет модельный год на границе поиска."""
            assert filters.model_year == 2027 and filters.year_from is None
            return listings

        async def get_listing(self, listing_id: str) -> CarListing:
            """Возвращает полную карточку по идентификатору."""
            return next(item for item in listings if item.external_id == listing_id)

    extract = AsyncMock(
        return_value=CarSearchFilters(
            brand="Audi",
            model="Q7",
            model_year=2027,
            nominal_engine_volume_cm3=3000,
            fuel_type="diesel или petrol",
            vehicle_condition="new",
        )
    )
    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda name: Provider())
    render = AsyncMock(return_value=PreparedOffer(pdf=b"offer", listing_url=candidate.source_url))
    monkeypatch.setattr("app.services.leasing_workflow._render_candidate", render)
    diagnostics = OfferDiagnostics()
    result = await prepare_offer(
        "Audi Q7, 2027 модельный год, 3,0 л",
        Settings(enabled_providers="auto_ru"),
        Decimal("0.22"),
        Decimal(0),
        diagnostics=diagnostics,
    )
    assert result is not None and result.listing_url == candidate.source_url
    assert render.await_args.args[0].listing.external_id == candidate.external_id
    assert "Audi Q7 II (4M)" in diagnostics.summary()
    assert (
        "не подтверждены запрошенный модельный год или соответствующее поколение"
        in diagnostics.summary()
    )
    assert diagnostics.summary().count("Нет подтверждённых сведений об оснащении для КП.") == 5


async def test_model_year_compares_recent_drom_listing_with_auto_ru(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сравнивает площадки по итоговой цене и отбрасывает просроченную публикацию Дрома."""
    now = datetime.now(UTC)
    drom = CarListing(
        source="drom",
        external_id="764587868",
        brand="Audi",
        model="Q7",
        title="Audi Q7, 2026",
        year=2026,
        published_at=now - timedelta(days=4),
        mileage_km=10,
        price=17800000,
        currency="RUB",
        country="RU",
        fuel_type="hybrid",
        color="black",
        equipment=["Подогрев сидений"],
        extra={
            "engine_volume_display": "3,0 л",
            "attributes": {"Поколение": "3 поколение", "Двигатель": "дизель, гибрид"},
        },
    )
    old = drom.model_copy(
        update={
            "external_id": "173923306",
            "published_at": now - timedelta(days=16),
            "source_updated_at": now,
            "price": Decimal(17490000),
        }
    )
    auto = drom.model_copy(
        update={
            "source": "auto_ru",
            "external_id": "1161195737-1b016d17",
            "title": "Audi Q7 III (G8)",
            "price": Decimal(18690000),
        }
    )

    class Provider:
        """Возвращает объявления с обеих площадок."""

        def __init__(self, source: str) -> None:
            """Запоминает объявления выбранной площадки."""
            self.listings = [auto] if source == "auto_ru" else [old, drom]

        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            """Возвращает выдачу по модельному году."""
            assert filters.search_recent_days == 14
            return self.listings

        async def get_listing(self, listing_id: str) -> CarListing:
            """Возвращает детальную карточку без модификации исходной даты."""
            return next(item for item in self.listings if item.external_id == listing_id)

    filters = CarSearchFilters(
        brand="Audi",
        model="Q7",
        model_year=2027,
        nominal_engine_volume_cm3=3000,
        fuel_type="diesel или petrol",
        vehicle_condition="new",
    )
    monkeypatch.setattr(
        "app.services.leasing_workflow.extract_request", AsyncMock(return_value=filters)
    )
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", Provider)
    render = AsyncMock(return_value=PreparedOffer(pdf=b"offer", listing_url=None))
    monkeypatch.setattr("app.services.leasing_workflow._render_candidate", render)
    diagnostics = OfferDiagnostics()
    result = await prepare_offer(
        "Audi Q7, 2027 модельный год, 3,0 л",
        Settings(enabled_providers="auto_ru,drom"),
        Decimal("0.22"),
        Decimal("200000"),
        diagnostics=diagnostics,
    )
    assert result is not None
    assert render.await_args.args[0].listing.external_id == drom.external_id
    assert render.await_args.args[1] == Decimal("21960000.00")
    assert "№ 173923306, 17 490 000 ₽ — Объявление опубликовано раньше" in diagnostics.summary()


@pytest.mark.asyncio
@pytest.mark.parametrize("year_from,year_to", [(None, None), (2021, None), (None, 2022)])
async def test_default_year_applies_only_when_no_year_requested(monkeypatch, year_from, year_to):
    seen = []

    async def extract(text, client):
        return CarSearchFilters(brand="Audi", model="A8", year_from=year_from, year_to=year_to)

    class Provider:
        async def search(self, filters):
            seen.append(filters)
            return []

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda name: Provider())
    diagnostics = OfferDiagnostics()
    result = await prepare_offer(
        "текст",
        Settings(enabled_providers="auto_ru"),
        Decimal("0.22"),
        Decimal(0),
        diagnostics=diagnostics,
    )
    assert result is None
    assert seen[0].year_from == (
        datetime.now().year if year_from is None and year_to is None else year_from
    )
    assert seen[0].year_to == year_to
    assert seen[0].search_recent_days == 14
    assert seen[0].search_max_mileage_km == 1_000
    assert seen[0].vehicle_condition is None
    assert seen[0].city is None
    assert seen[0].search_no_damage is True
    assert seen[0].search_in_stock is True
    summary = diagnostics.summary()
    assert "Поиск по запросу «Audi A8»" in summary
    assert "Раздел площадок — «Все»" in summary
    assert "География — все регионы России" in summary
    if year_to is None:
        assert f"Год выпуска — от {year_from or datetime.now().year}" in summary
    else:
        assert f"Год выпуска — до {year_to}" in summary
    assert "Пробег — до 1 000 км" in summary
    assert "Пробег — до 10 000 км" in summary
    assert "Период публикации — последние 14 дн." in summary
    assert "Период публикации — последние 30 дн." in summary
    assert "Наличие — в наличии, непроданные" in summary
    assert "Состояние — не битые" in summary
    assert summary.endswith("Подходящих вариантов не найдено.")


@pytest.mark.asyncio
async def test_logs_detail_failures_and_photo_rejection_with_listing_context(monkeypatch, caplog):
    year = datetime.now().year
    listings = [
        CarListing(
            source="auto_ru",
            external_id="bad-detail",
            source_url="https://example.com/1",
            brand="Mazi",
            model="A8",
            price=100,
            currency="RUB",
            country="RU",
            year=year,
        ),
        CarListing(
            source="auto_ru",
            external_id="bad-photo",
            source_url="https://example.com/2",
            brand="Audi",
            model="A8",
            price=200,
            currency="RUB",
            country="RU",
            year=year,
            equipment=["Климат-контроль"],
        ),
    ]

    async def extract(text, client):
        return CarSearchFilters(brand="Audi", model="A8")

    class Provider:
        async def search(self, filters):
            return listings

        async def get_listing(self, listing_id):
            if listing_id == "bad-detail":
                raise TimeoutError()
            return listings[1]

    async def review(urls, client):
        return ReviewedPhotos([], diagnostics={"photo_urls": 0, "downloaded_unique": 0})

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda name: Provider())
    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)
    with caplog.at_level(logging.INFO, logger="app.services.leasing_workflow"):
        with pytest.raises(RuntimeError, match="проверенным основным фото"):
            await prepare_offer(
                "text", Settings(enabled_providers="auto_ru"), Decimal("0.22"), Decimal(0)
            )
    assert (
        "id=bad-detail url=https://example.com/1 rejected: detail unavailable error=TimeoutError"
        in caplog.text
    )
    assert "id=bad-photo url=https://example.com/2 rejected: no verified front photo" in caplog.text
    assert "'downloaded_unique': 0" in caplog.text
    assert "listings filtered by the marketplace are not individually visible" in caplog.text


@pytest.mark.parametrize(
    ("brand", "model", "title", "expected"),
    [
        ("aston_martin", "dbx", "", ("Aston Martin", "DBX")),
        ("Aston_Martin", "dbx", "Aston Martin DBX707", ("Aston Martin", "DBX")),
        ("land_rover", "range_rover_sport", "", ("Land Rover", "Range Rover Sport")),
        ("rolls_royce", "ghost", "Новый Rolls-Royce Ghost II", ("Rolls-Royce", "Ghost")),
        ("mazda", "cx_5", "Mazda CX-5, 2024", ("Mazda", "CX-5")),
        ("BMW", "ix", "BMW iX xDrive50", ("BMW", "iX")),
        ("BMW", "ix3", "BMW iX3, 2026", ("BMW", "iX3")),
        ("BMW", "iX", "BMW ix", ("BMW", "iX")),
        ("audi", "e_tron", "Audi e-tron 55", ("Audi", "e-tron")),
        ("Kia", "rio", "Kia Rio, 2020", ("Kia", "Rio")),
        ("Toyota", "land_cruiser_300", "", ("Toyota", "Land Cruiser 300")),
    ],
)
def test_vehicle_name_for_print(
    brand: str,
    model: str,
    title: str,
    expected: tuple[str, str],
) -> None:
    """Сохраняет фирменный регистр и разделители без переноса чужой модификации."""
    listing = CarListing(
        source="auto_ru",
        external_id="1",
        brand=brand,
        model=model,
        title=title,
        price=100,
        currency="RUB",
        country="RU",
    )
    vehicle = display_vehicle(listing)
    assert (vehicle.make, vehicle.model) == expected


def test_auto_ru_group_name_on_cover_and_in_specs() -> None:
    """Печатает название дважды, сохраняя марку, модель и маршрут поиска после рендера."""
    url = "https://auto.ru/cars/new/group/aston_martin/dbx/24083480/24083482/1133747465-96acc877/"
    html = f"""
        <h1 class="CardHead__title">Aston Martin DBX S I, 2026</h1>
        <script type="application/ld+json">
        {{"@type":"Offer","url":"{url}","price":43046600,"priceCurrency":"RUB"}}
        </script>
    """
    (listing,) = parse_auto_ru_html(html, page_url=url)
    assert (listing.brand, listing.model) == ("Aston Martin", "dbx")
    listing.extra["equipment_display"] = "DBX S"
    pdf = render_offer(
        LeasingCandidate(listing, VatStatus.INCLUDED, Decimal(0)),
        Decimal(43246600),
        [sample_photo()],
    )
    pages = PdfReader(BytesIO(pdf)).pages
    assert len(pages) == 1
    text = "".join(pages[0].extract_text().split())
    assert text.count("AstonMartinDBX") == 2
    assert "Aston_Martin" not in text and "dbx" not in text
    assert (listing.brand, listing.model) == ("Aston Martin", "dbx")
    filters = CarSearchFilters(brand=listing.brand, model=listing.model)
    assert catalog_search_path(filters, "auto_ru") == "aston_martin/dbx"


def test_model_slug_and_empty_equipment_are_presentable():
    assert [display_model(x) for x in ("cx_5", "rx360", "a8", "iX", "Land Cruiser")] == [
        "CX-5",
        "RX360",
        "A8",
        "iX",
        "Land Cruiser",
    ]
    listing = CarListing(
        source="auto_ru",
        external_id="1",
        brand="mazda",
        model="cx_5",
        price=100,
        currency="RUB",
        country="RU",
    )
    pdf = render_offer(
        LeasingCandidate(listing, VatStatus.UNKNOWN, Decimal(0)), Decimal(100), [sample_photo()]
    )
    page = " ".join(PdfReader(BytesIO(pdf)).pages[0].extract_text().split())
    assert "CX-5" in page and "cx_5" not in page
    assert "Оснащение" in page and "требует уточнения" in page


@pytest.mark.asyncio
async def test_default_mileage_filters_and_refresh_selected_listing(monkeypatch):
    calls = []

    async def extract(text, client):
        return CarSearchFilters(
            brand="Mazda",
            model="CX-5",
            engine_volume_cm3=2000,
            power_hp=155,
            fuel_type="petrol",
            transmission="automatic",
        )

    class Provider:
        async def search(self, filters):
            calls.append(("filters", filters))
            return [self.listing()]

        def listing(self):
            return CarListing(
                source="auto_ru",
                external_id="1",
                brand="Mazda",
                model="cx_5",
                price=100,
                currency="RUB",
                country="RU",
                year=datetime.now().year,
                mileage_km=5,
                engine_volume_cm3=2000,
                power_hp=155,
                fuel_type="petrol",
                transmission="automatic",
                photos=["https://example.com/photo.jpg"],
            )

        async def get_listing(self, listing_id):
            calls.append(("detail", listing_id))
            car = self.listing()
            if sum(kind == "detail" for kind, _ in calls) > 1:
                car.equipment = ["Климат-контроль"]
            return car

    async def review(urls, client):
        return [b"photo"]

    async def to_thread(fn, *args):
        return fn(*args)

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda name: Provider())
    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)
    monkeypatch.setattr("app.services.leasing_workflow.asyncio.to_thread", to_thread)
    monkeypatch.setattr(
        "app.services.leasing_workflow.render_offer",
        lambda candidate, *args: ",".join(candidate.listing.equipment).encode(),
    )
    offer = await prepare_offer(
        "text", Settings(enabled_providers="auto_ru"), Decimal(0), Decimal(0)
    )
    assert offer is not None and offer.pdf.decode() == "Климат-контроль"
    filters = calls[0][1]
    assert filters.search_max_mileage_km == 1_000 and filters.year_from == datetime.now().year
    assert (
        filters.engine_volume_cm3,
        filters.power_hp,
        filters.fuel_type,
        filters.transmission,
    ) == (2000, 155, "petrol", "automatic")
    assert sum(kind == "detail" for kind, _ in calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_call", [1, 2])
@pytest.mark.parametrize(
    "error,expected_calls,success",
    [
        ("temporary", 3, True),
        ("restricted", 2, False),
    ],
)
async def test_listing_detail_retries_transient_failure(
    monkeypatch,
    error,
    expected_calls,
    success,
    failure_call,
):
    listing = CarListing(
        source="drom",
        external_id="1",
        brand="Mazda",
        model="CX-5",
        price=100,
        currency="RUB",
        country="RU",
        year=datetime.now().year,
        mileage_km=5,
        photos=["https://example.com/photo.jpg"],
        equipment=["Климат-контроль"],
    )
    calls = []

    async def extract(text, client):
        return CarSearchFilters(brand="Mazda", model="CX-5")

    class Provider:
        async def search(self, filters):
            return [listing]

        async def get_listing(self, listing_id):
            calls.append(listing_id)
            if len(calls) == failure_call:
                if error == "restricted":
                    raise ProviderAccessRestricted("challenge")
                raise ProviderUnavailable("temporary failure")
            return listing

    async def review(urls, client):
        return [b"photo"]

    async def no_wait(seconds):
        pass

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda name: Provider())
    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)
    monkeypatch.setattr("app.services.leasing_workflow.render_offer", lambda *args: b"pdf")
    monkeypatch.setattr("app.services.leasing_workflow.asyncio.sleep", no_wait)
    if success:
        offer = await prepare_offer(
            "text", Settings(enabled_providers="drom"), Decimal(0), Decimal(0)
        )
        assert offer is not None
    elif failure_call == 1:
        with pytest.raises(RuntimeError, match="не удалось загрузить их карточки"):
            await prepare_offer("text", Settings(enabled_providers="drom"), Decimal(0), Decimal(0))
    else:
        with pytest.raises(RuntimeError):
            await prepare_offer("text", Settings(enabled_providers="drom"), Decimal(0), Decimal(0))
    assert len(calls) == (1 if error == "restricted" and failure_call == 1 else expected_calls)


def test_bmw_xm_model_and_trim_are_not_repeated_in_hero() -> None:
    """Показывает модель XM один раз на обложке и привод с заглавной буквы."""
    listing = CarListing(
        source="test",
        external_id="xm",
        brand="BMW",
        model="xm",
        price=100,
        currency="RUB",
        country="RU",
        extra={"equipment_display": "XM 50e", "attributes": {"Привод": "полный"}},
    )
    pdf = render_offer(
        LeasingCandidate(listing, VatStatus.UNKNOWN, Decimal(0)),
        Decimal(100),
        [sample_photo()],
    )
    text = " ".join(PdfReader(BytesIO(pdf)).pages[0].extract_text().split())
    assert display_model(listing.model) == "XM"
    assert hero_trim("XM", "XM 50e") == "50e"
    assert hero_trim("XM", "XMax") == "XMax"
    assert "BMW xm" not in text
    assert "Привод Полный" in text
    assert "Комплектация XM 50e" in text


async def test_cheapest_after_refresh_can_be_in_next_batch(
    monkeypatch: pytest.MonkeyPatch,
    fortuner: CarListing,
) -> None:
    """После подорожания первой пятёрки выбирает шестую машину до рендера КП."""
    filters = CarSearchFilters(brand="Toyota", model="Fortuner", year_from=2026, trim="Luxury")
    offers = {
        str(i): fortuner.model_copy(
            update={
                "external_id": str(i),
                "source_url": f"https://example.com/{i}",
                "price": Decimal(1_000_000 + i * 10_000),
            },
        )
        for i in range(6)
    }
    seen: set[str] = set()

    async def detail(key: str) -> CarListing:
        """Поднимает цену первых пяти при обновлении, сохраняя цену шестой."""
        if key in seen and key != "5":
            return offers[key].model_copy(update={"price": Decimal(2_000_000)})
        seen.add(key)
        return offers[key]

    async def analyze(car: CarListing, client: object) -> tuple[CarListing, VatStatus]:
        """Оставляет исходные данные без обращения к модели."""
        return car, VatStatus.UNKNOWN

    provider = AsyncMock()
    provider.search.side_effect = [[], [], list(offers.values())]
    provider.get_listing.side_effect = detail
    monkeypatch.setattr("app.services.leasing_workflow.extract_request", AsyncMock(return_value=filters))
    monkeypatch.setattr("app.services.leasing_workflow.analyze_listing", analyze)
    monkeypatch.setattr(
        "app.services.leasing_workflow.prepare_reviewed_photos", AsyncMock(return_value=[b"cover"]),
    )
    monkeypatch.setattr(
        "app.services.leasing_workflow.render_offer", lambda car, total, photos: str(total).encode(),
    )
    offer = await prepare_offer(
        "Fortuner Luxury", Settings(enabled_providers="auto_ru"), Decimal("0.22"), Decimal(0),
        provider_factory=lambda name: provider,
    )
    assert offer and offer.listing_url == "https://example.com/5"
    assert offer.pdf == b"1281000.00"


async def test_ready_source_loads_before_slow_search_and_drom_refreshes_once(
    monkeypatch: pytest.MonkeyPatch,
    fortuner: CarListing,
) -> None:
    """Медленная выдача не задерживает карточки, уже подробный Дром обновляется перед КП."""
    started = asyncio.Event()
    auto = AsyncMock()
    auto.search.return_value = [fortuner]
    drom = AsyncMock()
    lower = fortuner.model_copy(
        update={
            "source": "drom", "price": Decimal(1000000), "source_url": "https://example.com/drom",
            "extra": {"details_fetched_at": datetime.now(UTC).isoformat()},
        },
    )

    async def auto_detail(key: str) -> CarListing:
        """Сигнализирует о начале чтения до появления выдачи Дрома."""
        started.set()
        return fortuner

    async def drom_search(filters: CarSearchFilters) -> list[CarListing]:
        """Отвечает после начала загрузки Авто.ру."""
        await started.wait()
        return [lower]

    async def analyze(car: CarListing, client: object) -> tuple[CarListing, VatStatus]:
        """Не изменяет загруженную карточку."""
        return car, VatStatus.UNKNOWN

    auto.get_listing.side_effect = auto_detail
    drom.search.side_effect = drom_search
    drom.get_listing.return_value = lower.model_copy(update={"price": Decimal(1100000)})
    filters = CarSearchFilters(brand="Toyota", model="Fortuner", year_from=2026)
    monkeypatch.setattr("app.services.leasing_workflow.extract_request", AsyncMock(return_value=filters))
    monkeypatch.setattr("app.services.leasing_workflow.analyze_listing", analyze)
    monkeypatch.setattr(
        "app.services.leasing_workflow.prepare_reviewed_photos", AsyncMock(return_value=[b"cover"]),
    )
    monkeypatch.setattr(
        "app.services.leasing_workflow.render_offer", lambda car, total, photos: str(total).encode(),
    )
    async with asyncio.timeout(3):
        offer = await prepare_offer(
            "Fortuner", Settings(enabled_providers="auto_ru,drom"), Decimal(0), Decimal(0),
            provider_factory={"auto_ru": auto, "drom": drom}.__getitem__,
        )
    assert offer and offer.listing_url == lower.source_url and offer.pdf == b"1100000.00"
    assert drom.get_listing.await_count == 1
