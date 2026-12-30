import json
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from app.core.config import Settings
from app.core.logging import JsonFormatter, log_context
from app.domain.markup import Markup
from app.domain.photo_colors import PhotoColorRequirements
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_exclusions import SellerExclusion, SellerMatchType, SellerRules
from app.domain.seller_type import SellerType
from app.mail.worker import poll_with_retry_delay
from app.providers.base import Provider as MarketplaceProvider
from app.providers.base import ProviderAccessRestricted, ProviderFailure, ProviderUnavailable
from app.providers.base import matches as provider_matches
from app.providers.model_routes import catalog_search_path
from app.services.leasing_selection import VatStatus, listing_rejections
from app.services.leasing_workflow import NoPreparedOffer, PreparedOffer, prepare_offer
from app.services.marketplace_search import OfferPreparationError, _search_marketplaces
from app.services.offer_cards import (
    _analysis_batches,
    _eligible_candidates,
    _excluded_location,
    _prioritize_details,
)
from app.services.offer_diagnostics import OfferDiagnostics
from app.services.photo_review import ReviewedPhotos
from app.services.provider_filter_rules import provider_filters
from pydantic import ValidationError

FIXED_MARKUP = Markup(Decimal(200_000), Decimal(0))
NO_MARKUP = Markup(Decimal(0), Decimal(0))

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


@pytest.mark.parametrize(
    ("bounds", "field"),
    [
        ({"year_min": 2025, "year_max": 2024}, "year"),
        ({"year_from": 2025, "year_to": 2024}, "year"),
        ({"price_min": 200, "price_max": 100}, "price"),
    ],
)
def test_search_rejects_reversed_ranges(bounds: dict[str, int], field: str) -> None:
    """Запрещает обратные диапазоны, включая прежние имена полей сохранённого запроса."""
    with pytest.raises(ValidationError, match=f"{field}_min must not exceed {field}_max"):
        CarSearchFilters.model_validate(bounds)


def test_provider_search_rules_keep_marketplace_specific_filters() -> None:
    """Не переносит уточнения модели и цены одной площадки в запрос другой."""
    request = CarSearchFilters(
        brand="BMW",
        model="ZX",
        modification="123 Sport",
        year_from=2025,
        year_to=2026,
        price_min=Decimal(100),
        price_max=Decimal(200),
        currency="RUB",
    )
    search = CarSearchFilters(brand="BMW", model="ZX")
    drom = provider_filters("drom", request, search)
    avito = provider_filters("avito", request, search)
    codex = provider_filters("codex", request, search)

    assert (drom.model, drom.price_min, drom.year_from, drom.year_to) == (
        "ZX123",
        None,
        2025,
        2026,
    )
    assert (avito.model, avito.price_min, avito.price_max, avito.currency) == (
        "ZX",
        Decimal(100),
        Decimal(200),
        "RUB",
    )
    assert (codex.model, codex.price_min, codex.year_from) == ("ZX", None, 2025)
    auto_ru = provider_filters("auto_ru", request, search.model_copy(update={"model": "ZX123"}))
    assert auto_ru.model == "ZX"


async def test_alternative_zeekr_models_search_separately_and_accept_both() -> None:
    """Ищет 8X и 9X по отдельным маршрутам и допускает обе модели в итоговый подбор."""
    listings = {
        model: CarListing(
            source="auto_ru",
            external_id=model,
            brand="Zeekr",
            model=model,
            title=f"Zeekr {model}",
            price=8_000_000,
            currency="RUB",
            country="RU",
            year=2026,
        )
        for model in ("8X", "9X", "001")
    }
    routes: list[str | None] = []

    class Marketplace:
        """Возвращает объявления для запрошенного каталожного маршрута."""

        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            """Проверяет доступный маршрут и фильтрует карточку как адаптер площадки."""
            routes.append(catalog_search_path(filters, "auto_ru"))
            return [item for item in listings.values() if provider_matches(item, filters)]

    filters = CarSearchFilters(brand="Zeekr", model="8X или 9X", year_from=2026)
    results = await _search_marketplaces(
        ["auto_ru"],
        filters,
        None,
        provider_factory=lambda _: Marketplace(),
    )
    assert routes == ["zeekr/8x", "zeekr/9x"]
    assert {item.model for item in results["auto_ru"][1]} == {"8X", "9X"}
    assert all(not list(listing_rejections(listings[model], filters)) for model in ("8X", "9X"))
    assert "model" in listing_rejections(listings["001"], filters)


@pytest.mark.parametrize(
    ("city", "excluded"),
    [
        ("Чечня", True),
        ("Грозный", True),
        ("ДОНЕЦК", True),
        ("Луганск", True),
        ("г. Владикавказ", True),
        ("Приморский край, г. Владивосток", True),
        ("Находка, Приморский край", False),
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
    batches = _analysis_batches([listing, allowed], CarSearchFilters(), Decimal(0), NO_MARKUP)
    assert next(batches)[0] == [allowed]


def test_detail_shortlist_uses_cheapest_across_marketplaces() -> None:
    """Выбирает общие 15 самых дешёвых, пропуская известное несоответствие заявке."""
    filters = CarSearchFilters(brand="Zeekr", model="8X", vehicle_condition="used")
    results = {
        source: (
            None,
            [
                CarListing(
                    source=source,
                    external_id=str(index),
                    brand="Zeekr",
                    model="8X",
                    price=Decimal(7_000_000 + index * 100_000 + offset),
                    currency="RUB",
                    country="RU",
                    extra={"vehicle_condition": "new"} if index == 0 else {},
                )
                for index in range(20)
            ],
        )
        for source, offset in (("auto_ru", 0), ("drom", 50_000))
    }
    selected = _prioritize_details(results, filters, OfferDiagnostics())
    assert len(selected) == 38
    assert {car.source for _, car in selected} == {"auto_ru", "drom"}
    assert all(car.external_id != "0" for _, car in selected)
    assert [car.price for _, car in selected] == sorted(car.price for _, car in selected)
    assert selected[14][1].price == Decimal(7_800_000)


async def test_offer_loads_unique_batches_across_search_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Вся выдача загружается партиями по 15 без дублей при расширении поиска."""
    filters = CarSearchFilters(brand="Zeekr", model="8X", year_from=2026)
    providers = {}
    for source, offset in (("auto_ru", 0), ("drom", 50_000)):
        listings = [
            CarListing(
                source=source,
                external_id=str(index),
                brand="Zeekr",
                model="8X",
                price=Decimal(7_000_000 + index * 100_000 + offset),
                currency="RUB",
                country="RU",
                year=2026,
            )
            for index in range(20)
        ]
        provider = AsyncMock()
        provider.search.return_value = listings
        provider.get_listing.side_effect = {car.external_id: car for car in listings}.__getitem__
        providers[source] = provider
    monkeypatch.setattr("app.services.leasing_workflow._extract_filters", AsyncMock(return_value=filters))
    checkpoints: list[int] = []

    async def no_offer(*args: object) -> None:
        """Фиксирует число загруженных карточек между попытками подготовки КП."""
        checkpoints.append(sum(provider.get_listing.await_count for provider in providers.values()))

    monkeypatch.setattr("app.services.leasing_workflow._prepare_from_results", no_offer)
    diagnostics = OfferDiagnostics()
    offer = await prepare_offer(
        "Zeekr 8X",
        Settings(enabled_providers="auto_ru,drom"),
        Decimal(0),
        NO_MARKUP,
        provider_factory=providers.__getitem__,
        diagnostics=diagnostics,
    )
    assert offer is None
    assert diagnostics.search_results() == {
        "auto_ru": {"count": 20, "failure": None},
        "drom": {"count": 20, "failure": None},
    }
    assert checkpoints[:3] == [15, 30, 40]
    assert checkpoints[-1] == 40
    for provider in providers.values():
        assert {call.args[0] for call in provider.get_listing.await_args_list} == {
            str(index) for index in range(20)
        }
    assert all(provider.search.await_count > 1 for provider in providers.values())


def test_bmw_x7_ranks_by_offer_price_without_discarding_unknown_vat() -> None:
    """Более дорогой X7 с НДС выгоднее дешёвого без НДС, цену остальных можно уточнить."""
    listings = [
        CarListing(
            source="auto_ru",
            external_id=str(index),
            brand="BMW",
            model="X7",
            price=price,
            description_original=description,
            currency="RUB",
            country="RU",
        )
        for index, (price, description) in enumerate(
            [(14_000_000, ""), (13_350_000, "Цена без НДС"), (15_290_000, "Цена с НДС")],
        )
    ]
    selected = _prioritize_details(
        {"auto_ru": (AsyncMock(), listings)},
        CarSearchFilters(brand="BMW", model="X7", budget_rub=17_000_000),
        OfferDiagnostics(),
        vat=Decimal("0.22"),
        markup=FIXED_MARKUP,
    )
    assert [car.price for _, car in selected] == [15_290_000, 13_350_000, 14_000_000]


@pytest.mark.parametrize(
    ("included", "address", "other_price"),
    [
        (True, "Москва", 4_550_000),
        (True, "Москва", 4_000_000),
        (False, "Москва", 4_550_000),
        (True, "Республика Дагестан, Махачкала, ул. Максима Горького, 20", 4_550_000),
        (True, "Респ. Дагестан, с. Гуниб", 4_550_000),
        (True, "", 4_550_000),
        (True, None, 4_550_000),
    ],
)
async def test_bmw_x1_compares_reference_with_other_listings(
    monkeypatch: pytest.MonkeyPatch,
    included: bool,
    address: str | None,
    other_price: int,
) -> None:
    """Пример из письма участвует в общем сравнении с учётом НДС, бюджета и адреса."""
    url = "https://www.avito.ru/moskva/avtomobili/bmw_x1_2.0_amt_2024_55_184_km_8533912964"
    text = f"BMW X1 до 5.8 млн с НДС ({url}?utm_campaign=native)"
    filters = CarSearchFilters(
        brand="BMW",
        model="X1",
        year_from=2024,
        year_to=2024,
        budget_rub=5_800_000,
        vat_required=True,
        vehicle_condition="used",
        max_mileage_km=55_184,
        search_request=text,
    )
    reference = CarListing(
        source="avtonika",
        external_id="internal",
        source_url=url,
        city="Москва",
        brand="BMW",
        model="X1",
        year=2024,
        mileage_km=55_184,
        price=5_578_000,
        currency="RUB",
        country="RU",
        photos=["https://example.com/photo.jpg"],
        equipment=[],
    )
    other = reference.model_copy(
        update={
            "external_id": "other",
            "source_url": url.replace("8533912964", "8533912965"),
            "price": Decimal(other_price),
            "equipment": ["Подогрев сидений"],
        },
    )
    provider = AsyncMock()
    provider.search.return_value = [other, reference]
    detail = reference.model_copy(
        update={"description_original": "Цена с НДС" if included else ""},
    )
    provider.get_listing.side_effect = {"internal": detail, "other": other}.__getitem__

    async def read_avito(link: str) -> CarListing:
        """Возвращает расположение с оригинальной площадки независимо от данных агрегатора."""
        actual = address if link == url else "Самара"
        if actual is None:
            raise ProviderUnavailable("Нет доступа к карточке")
        return reference.model_copy(
            update={
                "source": "avito",
                "source_url": link,
                "external_id": link.rsplit("_", 1)[1],
                "equipment": ["Кожаный руль", "Камера заднего вида"],
                "extra": {
                    "avito_listing_address": actual,
                    "seller_type": "business" if link == url else "individual",
                },
            },
        )

    monkeypatch.setattr(
        "app.services.leasing_workflow._extract_filters", AsyncMock(return_value=filters),
    )
    monkeypatch.setattr(
        "app.services.leasing_workflow.analyze_listing",
        AsyncMock(side_effect=lambda car, client: (car, VatStatus.UNKNOWN)),
    )
    monkeypatch.setattr(
        "app.services.leasing_workflow.prepare_reviewed_photos", AsyncMock(return_value=[b"photo"]),
    )
    render = Mock(return_value=b"pdf")
    monkeypatch.setattr("app.services.leasing_workflow.render_offer", render)
    diagnostics = OfferDiagnostics()
    offer = await prepare_offer(
        text,
        Settings(enabled_providers="avtonika"),
        Decimal("0.22"),
        FIXED_MARKUP,
        provider_factory=lambda name: provider,
        read_avito=read_avito,
        diagnostics=diagnostics,
    )
    reference_allowed = included and address == "Москва" and other_price == 4_550_000
    assert offer == PreparedOffer(b"pdf", url if reference_allowed else other.source_url)
    assert render.call_args
    equipment = render.call_args.args[0].listing.equipment
    assert "Камера заднего вида" in equipment
    assert ("Подогрев сидений" in equipment) is not reference_allowed
    rows = diagnostics.comparison("BMW X1", offer.listing_url)
    assert {row["url"] for row in rows} == {url, other.source_url}
    assert [row["url"] for row in rows if row["selected"]] == [offer.listing_url]
    assert all(row["offer_rub"] and not row["reason"] for row in rows if row["selected"])
    assert offer.calculation is not None
    assert offer.calculation.total_rub == offer.price_rub
    assert offer.calculation.listing_price_rub == offer.listing_price_rub
    assert offer.calculation.markup_rub == 200_000
    assert offer.calculation.vat_status == (
        VatStatus.INCLUDED if reference_allowed else VatStatus.UNKNOWN
    )
    assert offer.seller_type == (SellerType.BUSINESS if reference_allowed else SellerType.INDIVIDUAL)
    assert offer.listing_city == ("Москва" if reference_allowed else "Самара")


async def test_provider_failure_logs_safe_reason_and_cause(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Диагностика сохраняет причину без текста исключения и данных письма."""

    def failing_provider(name: str) -> MarketplaceProvider:
        """Имитирует сбой источника с конфиденциальной первопричиной."""
        try:
            raise ValueError("secret from provider")
        except ValueError as exc:
            raise ProviderUnavailable(
                "произвольная ошибка адаптера",
                reason=ProviderFailure.LOAD,
            ) from exc

    diagnostics = OfferDiagnostics()
    with caplog.at_level(logging.WARNING), log_context(mail_uid=315):
        with pytest.raises(OfferPreparationError):
            await _search_marketplaces(
                ["auto_ru"],
                CarSearchFilters(),
                None,
                provider_factory=failing_provider,
                diagnostics=diagnostics,
            )
        record = next(record for record in caplog.records if "exceptions=" in record.getMessage())
        formatted = JsonFormatter("leasing").format(record)
    payload = json.loads(formatted)
    assert diagnostics.search_results() == {
        "auto_ru": {"count": None, "failure": "load_or_parse_failed"},
    }
    assert payload["mail_uid"] == 315
    assert payload["provider"] == "auto_ru"
    assert payload["outcome"] == "failed"
    assert payload["duration_ms"] >= 0
    assert payload["reason"] == "load_or_parse_failed"
    assert "reason=load_or_parse_failed" in payload["message"]
    assert "ProviderUnavailable -> ValueError" in payload["message"]
    assert "secret from provider" not in formatted


async def test_empty_search_after_timeout(caplog: pytest.LogCaptureFixture) -> None:
    """Отличает восстановление после таймаута от окончательного отказа площадки."""
    provider = AsyncMock()
    error = ProviderUnavailable("секрет")
    error.__cause__ = TimeoutError("секрет")
    provider.search.side_effect = [error, error, []]
    with caplog.at_level(logging.INFO):
        results = await _search_marketplaces(
            ["auto_ru"],
            CarSearchFilters(brand="BMW", model="X3"),
            None,
            provider_factory=lambda _: provider,
        )
    assert results["auto_ru"][1] == []
    formatter = JsonFormatter("leasing")
    events = [json.loads(formatter.format(record)) for record in caplog.records]
    retry, second, empty = [event for event in events if event.get("event") == "marketplace_search"]
    assert [retry["delay_seconds"], second["delay_seconds"]] == [1, 2]
    assert retry["outcome"] == "retry" and retry["reason"] == "timeout"
    assert empty["outcome"] == "empty" and empty["listing_count"] == 0
    assert "секрет" not in str(events)


async def test_search_does_not_repeat_http_429() -> None:
    """Останавливает поиск даже при общем типе ошибки с HTTP 429."""
    provider = AsyncMock()
    provider.search.side_effect = [ProviderUnavailable(status_code=429), []]
    with pytest.raises(OfferPreparationError):
        await _search_marketplaces(
            ["avito"],
            CarSearchFilters(brand="BMW", model="X3"),
            None,
            provider_factory=lambda _: provider,
        )


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Атлас", SellerMatchType.WORD_PREFIX),
        ("  АТЛАС   Краснодар", SellerMatchType.WORD_PREFIX),
        ("Атлас-Сочи", SellerMatchType.WORD_PREFIX),
        ("Атласный", None),
        ("Атлас24", None),
        ("АвтоАтлас", None),
        ("Тест Авто Сочи", None),
        ("  ТЕСТ   Авто ", SellerMatchType.EXACT),
        (None, None),
    ],
)
def test_seller_name_boundaries(name: str | None, expected: SellerMatchType | None) -> None:
    """Расширяет только выбранную запись и не ищет название продавца в заголовке авто."""
    rules = SellerRules.from_entries(
        [
            SellerExclusion(uuid4(), "Атлас", SellerMatchType.WORD_PREFIX),
            SellerExclusion(uuid4(), "Тест Авто"),
        ],
    )
    listing = CarListing(
        source="avito",
        external_id="1",
        brand="Geely",
        model="Atlas",
        title="Атлас Сочи",
        price=4_000_000,
        currency="RUB",
        country="RU",
        extra={"seller_organization": name} if name else {},
    )
    assert rules.match(listing) == expected


@pytest.mark.parametrize(("known_in_search", "fetches"), [(True, []), (False, ["1"])])
@pytest.mark.parametrize("match_type", list(SellerMatchType))
async def test_offer_skips_excluded_seller(
    monkeypatch: pytest.MonkeyPatch,
    known_in_search: bool,
    fetches: list[str],
    match_type: SellerMatchType,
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
    seller = "  ТЕСТ   Авто " if match_type == SellerMatchType.EXACT else "Тест Авто Сочи"
    detail = listing.model_copy(update={"extra": {"seller_organization": seller}})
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
        NO_MARKUP,
        excluded_sellers=SellerRules.from_entries(
            [SellerExclusion(uuid4(), "Тест Авто", match_type)],
        ),
        diagnostics=diagnostics,
    )
    assert result is None
    assert fetched == fetches
    assert "Организация продавца исключена из подбора." in diagnostics.summary()
    if match_type == SellerMatchType.WORD_PREFIX:
        assert "Совпало начало названия." in diagnostics.summary()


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
    filters = CarSearchFilters(brand="Lexus", model=model, modification=modification)
    await _search_marketplaces(
        list(providers), filters, None, provider_factory=providers.__getitem__,
    )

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
    filters = CarSearchFilters(brand="Mercedes-Benz", model="G", modification="G 63 AMG")
    await _search_marketplaces(
        list(providers), filters, None, provider_factory=providers.__getitem__,
    )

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
        NO_MARKUP,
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
        NO_MARKUP,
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
        await prepare_offer("text", Settings(enabled_providers="auto_ru"), Decimal(0), NO_MARKUP)
    assert "internal detail" not in str(error.value)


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
    with caplog.at_level(logging.INFO, logger="app.services"):
        with pytest.raises(NoPreparedOffer, match="оснащение"):
            await prepare_offer(
                "Audi A8",
                Settings(enabled_providers="auto_ru"),
                Decimal("0.22"),
                Markup(Decimal(50), Decimal(0)),
            )
    assert "id=wrong-color" in caplog.text
    assert "rejected: ['color']" in caplog.text
    assert "id=over-budget" in caplog.text
    assert "score=0" in caplog.text
    assert "final_price=305.00 within_budget=False" in caplog.text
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
    caplog: pytest.LogCaptureFixture,
    enabled: str,
    expected: list[str],
) -> None:
    """Передаёт город и обе границы года только выбранным площадкам без дублей."""
    caplog.set_level(logging.WARNING)
    filters = CarSearchFilters(
        brand="Porsche",
        model="Panamera",
        city="Москва или Самара",
        year_from=2026,
        year_to=2027,
        vehicle_condition="used",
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
        NO_MARKUP,
    )

    assert result is None
    assert calls == expected * 4
    if "encar" in enabled:
        assert "Unsupported leasing providers in configuration: ['encar', 'mobile_de']" in caplog.text
    for name, provider in providers.items():
        queries = [call.args[0] for call in provider.search.await_args_list]
        assert all(query.countries == ["RU"] for query in queries), name
        assert [query.city for query in queries] == ["Москва или Самара"] * 2 + [None] * 2, name
        assert all(query.vehicle_condition is None for query in queries), name
        assert all(query.search_max_mileage_km == 10_000 for query in queries), name
        assert [(query.year_from, query.year_to) for query in queries] == [
            (2026, 2027),
            (2024, 2025),
        ] * 2, name


@pytest.mark.parametrize("location", ["local", "cached", "national"])
async def test_offer_expands_to_russia_after_local_search(
    monkeypatch: pytest.MonkeyPatch,
    location: str,
) -> None:
    """Выбирает местную машину или находит её по РФ среди прежних и новых карточек."""
    filters = CarSearchFilters(brand="Volkswagen", model="Tavendor", city="Челябинск")
    candidate = CarListing(
        source="auto_ru",
        external_id="candidate",
        source_url="https://example.com/candidate",
        brand="Volkswagen",
        model="Tavendor",
        city="Челябинск" if location == "local" else "Екатеринбург",
        price=5_000_000,
        year=2026,
        currency="RUB",
        country="RU",
        equipment=["Подогрев сидений"],
    )
    excluded = candidate.model_copy(
        update={
            "external_id": "excluded",
            "source_url": "https://example.com/excluded",
            "city": "Владивосток",
            "price": Decimal(3_000_000),
        },
    )
    others = [
        candidate.model_copy(
            update={
                "external_id": str(index),
                "city": "Казань",
                "price": Decimal(4_000_000),
                "source_url": f"https://example.com/{index}",
                "mileage_km": 50_000,
            },
        )
        for index in range(15)
    ]
    cards = {car.external_id: car for car in [candidate, excluded, *others]}
    cities: list[str | None] = []

    class Marketplace:
        """Имитирует выдачу с объявлениями из соседних городов."""

        async def search(self, query: CarSearchFilters) -> list[CarListing]:
            """Показывает подходящую машину только на одном из этапов."""
            cities.append(query.city)
            if query.city:
                if location == "cached":
                    return [candidate]
                return others if location == "national" else [*others, candidate]
            return [excluded, candidate] if location == "national" else [excluded]

        async def get_listing(self, external_id: str) -> CarListing:
            """Подтверждает актуальность карточки."""
            return cards[external_id]

    monkeypatch.setattr(
        "app.services.leasing_workflow._extract_filters",
        AsyncMock(return_value=filters),
    )
    monkeypatch.setattr(
        "app.services.leasing_workflow.prepare_reviewed_photos",
        AsyncMock(return_value=ReviewedPhotos([b"cover"])),
    )
    monkeypatch.setattr("app.services.leasing_workflow.render_offer", lambda *args: b"offer")
    offer = await prepare_offer(
        "Volkswagen Tavendor в Челябинске",
        Settings(enabled_providers="auto_ru"),
        Decimal(0),
        NO_MARKUP,
        provider_factory=lambda _: Marketplace(),
    )
    assert offer is not None and offer.listing_url == candidate.source_url
    assert cities[0] == "Челябинск"
    assert (None in cities) == (location != "local")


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
        NO_MARKUP,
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
            "published_at": now - timedelta(days=21),
            "source_updated_at": now,
            "price": Decimal(17490000),
        }
    )
    expired = old.model_copy(
        update={
            "external_id": "173923307",
            "published_at": now - timedelta(days=31),
            "price": Decimal(17_000_000),
        },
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
            self.listings = [auto] if source == "auto_ru" else [expired, old, drom]

        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            """Возвращает выдачу по модельному году."""
            assert filters.search_recent_days == 30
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
        Markup(),
        diagnostics=diagnostics,
    )
    assert result is not None
    assert render.await_args.args[0].listing.external_id == old.external_id
    assert render.await_args.args[1] == Decimal("21977934.00")
    assert "№ 173923307, 17 000 000 ₽ — Объявление опубликовано раньше" in diagnostics.summary()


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
        NO_MARKUP,
        diagnostics=diagnostics,
    )
    assert result is None
    assert seen[0].year_from == (
        datetime.now().year if year_from is None and year_to is None else year_from
    )
    assert seen[0].year_to == year_to
    assert seen[0].search_recent_days == 30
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
    with caplog.at_level(logging.INFO, logger="app.services"):
        with pytest.raises(RuntimeError, match="проверенным основным фото"):
            await prepare_offer(
                "text", Settings(enabled_providers="auto_ru"), Decimal("0.22"), NO_MARKUP
            )
    assert (
        "id=bad-detail url=https://example.com/1 rejected: detail unavailable error=TimeoutError"
        in caplog.text
    )
    assert "id=bad-photo url=https://example.com/2 rejected: no verified front photo" in caplog.text
    assert "'downloaded_unique': 0" in caplog.text
    assert "listings filtered by the marketplace are not individually visible" in caplog.text


async def test_model_year_in_description_after_first_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверяет вторую партию и не подменяет модельный год календарным или индексом мотора."""
    filters = CarSearchFilters(
        brand="Mercedes-Benz",
        model="G-Class",
        year_from=2026,
        model_year=2027,
        modification="G 450d",
        restyling="any",
    )
    cars = [
        CarListing(
            source="auto_ru",
            external_id=str(index),
            source_url=f"https://example.com/{index}",
            brand="Mercedes-Benz",
            model="G-Class",
            title="Mercedes-Benz G-Класс 450 d III (W465) Рестайлинг",
            year=2026,
            price=23_000_000 + index,
            currency="RUB",
            country="RU",
            photos=["https://example.com/photo.jpg"],
            equipment=["Подогрев сидений"],
        )
        for index in range(17)
    ]
    details = {car.external_id: car for car in cars}
    winner = cars[-1].model_copy(
        update={"description_original": "Выпуск 2026, 2027 модельный год. Капот без петель."},
    )
    details["16"] = winner
    details["15"] = winner.model_copy(
        update={
            "external_id": "15",
            "source_url": cars[15].source_url,
            "title": "Mercedes-Benz G-Класс 400 d Рестайлинг",
        },
    )
    provider = AsyncMock()
    provider.search.return_value = cars
    provider.get_listing.side_effect = details.__getitem__
    monkeypatch.setattr(
        "app.services.leasing_workflow._extract_filters", AsyncMock(return_value=filters),
    )
    monkeypatch.setattr(
        "app.services.leasing_workflow.analyze_listing",
        AsyncMock(side_effect=lambda car, client: (car, VatStatus.UNKNOWN)),
    )
    monkeypatch.setattr(
        "app.services.leasing_workflow.prepare_reviewed_photos", AsyncMock(return_value=[b"photo"]),
    )
    monkeypatch.setattr("app.services.leasing_workflow.render_offer", lambda *args: b"pdf")
    offer = await prepare_offer(
        "G 450d 2027 модельный год",
        Settings(enabled_providers="auto_ru"),
        Decimal(0),
        NO_MARKUP,
        provider_factory=lambda name: provider,
    )
    assert offer == PreparedOffer(b"pdf", winner.source_url)
