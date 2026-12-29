"""Проверки платной выдачи через локальный транспорт без доступа к Apify."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest
from app.core.config import Settings
from app.domain.errors import InvalidListing, ListingExcluded
from app.domain.markup import Markup
from app.domain.schemas import CarListing, CarSearchFilters
from app.providers.apify_avito import ApifyAvito, ApifySearchProvider
from app.providers.base import ProviderAccessRestricted, ProviderRequestRejected
from app.providers.registry import get_provider, request_providers
from app.services.leasing_selection import VatStatus
from app.services.leasing_workflow import prepare_offer
from app.services.offer_cards import _OfferCards
from app.services.offer_diagnostics import OfferDiagnostics
from app.services.offer_location import confirm_offer_location
from pydantic import SecretStr


async def test_budget_and_local_filters_across_attempts() -> None:
    """Повторно фильтрует выдачу для того же письма и ограничивает платные запуски."""
    settings = Settings(apify_token=SecretStr("offline-test"), apify_avito_max_runs=2)
    filters = CarSearchFilters(
        brand="Zeekr",
        model="9X",
        price_max=Decimal(10_000_000),
        countries=["RU"],
        currency="RUB",
        search_max_mileage_km=1000,
        search_in_stock=True,
        search_no_damage=True,
    )
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        """Возвращает объявления с конфликтом цены, модели, наличия и идентификатора."""
        nonlocal calls
        calls += 1
        assert json.loads(request.content)["query"] == "Zeekr 9X"
        base = {
            "title": "Zeekr 9X 2.0 AT, 2025, 1 800 км",
            "params": "1 800 км, 2.0 AT (898 л.с.), внедорожник, полный, гибрид",
            "price": 9_100_000,
            "currency": "RUB",
        }
        rows = [
            {"listingId": str(i), "url": f"https://www.avito.ru/moskva/avtomobili/car_{i}", **base}
            for i in range(100000, 100009)
        ]
        rows[1]["priceText"] = "10 220 000 ₽"
        rows[2]["title"] = "Zeekr 8X 2.0 AMT, 2026"
        rows[3]["listingId"] = "999999"
        rows[4]["badges"] = ["Под заказ"]
        rows[5]["title"] = "Zeekr 9X 2.0 AT, 2025, битый, 1 800 км"
        rows[6]["url"] = "https://example.org/moskva/avtomobili/car_100006"
        rows[7]["location"] = "Бишкек"
        rows[8]["description"] = "Автомобиль доступен только под заказ."
        return httpx.Response(200, json=[*rows, rows[0]])

    async with httpx.AsyncClient(
        base_url=str(settings.apify_api_url),
        transport=httpx.MockTransport(respond),
    ) as client:
        factory = partial(get_provider, apify=ApifyAvito(settings, client))
        providers = request_providers(factory)
        assert not await providers("avito").search(filters)
        extended = filters.model_copy(update={"search_max_mileage_km": 10_000})
        (car,) = await providers("avito").search(extended)
        assert (car.external_id, car.mileage_km, car.power_hp) == ("100000", 1800, 898)
        assert car.price == 9_100_000 and car.fuel_type == "hybrid"
        with pytest.raises(ProviderAccessRestricted):
            await providers("avito").search(filters.model_copy(update={"model": "8X"}))
        assert calls == 2
        await request_providers(factory)("avito").search(extended)
        assert calls == 4


@pytest.mark.parametrize("failure", ["timeout", "diagnostic", "invalid", "empty", "no_token"])
async def test_failed_search_never_restarts_paid_run(failure: str) -> None:
    """Отличает пустой ответ от отказов без второго списания при повторе этапа."""
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        """Имитирует обрыв связи или диагностическую строку Dami Studio."""
        nonlocal calls
        calls += 1
        if failure == "timeout":
            raise httpx.ReadTimeout("timeout", request=request)
        if failure == "invalid":
            return httpx.Response(200, text="not JSON")
        code = "NO_RESULTS" if failure == "empty" else "BAD_RESPONSE"
        return httpx.Response(200, json=[{"_diagnostic": True, "errorCode": code}])

    settings = Settings(apify_token=SecretStr("" if failure == "no_token" else "offline-test"))
    async with httpx.AsyncClient(
        base_url=str(settings.apify_api_url),
        transport=httpx.MockTransport(respond),
    ) as client:
        provider = get_provider("avito", apify=ApifyAvito(settings, client))
        filters = CarSearchFilters(brand="Toyota", model="Camry")
        for _ in range(2):
            if failure == "empty":
                assert await provider.search(filters) == []
            elif failure == "no_token":
                with pytest.raises(ProviderAccessRestricted):
                    await provider.search(filters)
            else:
                with pytest.raises(ProviderRequestRejected):
                    await provider.search(filters)
        assert calls == (0 if failure == "no_token" else 2)


_URL = "https://www.avito.ru/moskva/avtomobili/prado_"
_TITLE = "Toyota Land Cruiser Prado 2.4 AT, 2026"


def _ad(identifier: int) -> dict[str, str | int]:
    """Возвращает входные данные поисковой выдачи без персональных данных продавца."""
    return {
        "listingId": identifier,
        "url": _URL + str(identifier),
        "title": _TITLE,
        "price": 10_400_000,
        "currency": "RUB",
        "publishedAt": datetime.now(UTC).isoformat(),
    }


def _detail(identifier: int) -> dict[str, str | int | bool]:
    """Воспроизводит формат полной карточки с предложением привезти и другие модели."""
    return {
        "listing_id": identifier,
        "avito_url": _URL + str(identifier),
        "title": _TITLE,
        "category": "Автомобили",
        "is_active": True,
        "is_closed": False,
        "has_full_details": True,
        "scraped_at": datetime.now(UTC).isoformat(),
        "car_year": 2026,
        "vehicle_type": "Новые",
        "price": 10_500_000,
        "price_text": "10 500 000 ₽",
        "price_currency": "RUB",
        "city": "Москва",
        "address": "Москва, Кутузовский пр-т, 48",
        "seller_type": "Компания",
        "description": (
            "Новый автомобиль в наличии!\nНе нашли подходящий автомобиль?\n"
            "Соберем под вас конфигурацию и привезем автомобиль под заказ."
        ),
        "specs": "Год выпуска: 2026 | Тип двигателя: Бензин | Цвет: Чёрный | "
        "Комплектация: Люкс | Тип кузова: Внедорожник | Модификация: 2.4 AT (279 л.с.)",
        "equipment": "Салон: Кожа | Обогрев: Передних сидений, Руля | Цвет салона: Чёрный | "
        "Данные о ТО: На гарантии",
        "image_urls": "https://10.img.avito.st/image/1/a, https://example.org/1.jpg, "
        "https://10.img.avito.st/image/1/b",
    }


async def test_batch_and_fresh_price_before_offer() -> None:
    """Смена цены и снятие с продажи при обновлении исключают старое КП."""
    searches: list[tuple[str, int]] = []
    batches: list[list[str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Отдаёт пересекающиеся выдачи и карточки в обратном порядке."""
        payload = json.loads(request.content)
        assert request.headers["authorization"] == "Bearer offline-test"
        assert request.url.params["maxTotalChargeUsd"] == "0.04"
        assert "личный текст" not in request.content.decode()
        if "dami_studio" in request.url.path:
            searches.append((payload["sort"], payload["maxItems"]))
            ids = [100001, 100002] if payload["sort"] == "cheapest" else [100002, 100003]
            return httpx.Response(200, json=[_ad(i) for i in ids])
        batches.append(payload["startUrls"])
        if len(batches) == 1:
            return httpx.Response(200, json=[_detail(100003), _detail(100001), _detail(199999)])
        return httpx.Response(
            200,
            json=[
                {**_detail(100001), "is_closed": True},
                {**_detail(100003), "price": 10_750_000, "price_text": "10 750 000 ₽"},
            ],
        )

    settings = Settings(apify_token=SecretStr("offline-test"), apify_omkar_max_runs=2)
    async with httpx.AsyncClient(
        base_url=str(settings.apify_api_url),
        transport=httpx.MockTransport(respond),
    ) as client:
        factory = request_providers(partial(get_provider, apify=ApifyAvito(settings, client)))
        provider = factory("avito")
        filters = CarSearchFilters(
            brand="Toyota",
            model="Land Cruiser Prado",
            search_in_stock=True,
            search_request="личный текст",
            limit=50,
        )
        cars = await provider.search(filters)
        assert len(cars) == 3
        cards, diagnostics = _OfferCards(), OfferDiagnostics()
        await cards.load_batch(
            {"avito": (provider, cars)},
            [(provider, car) for car in cars],
            diagnostics,
            refresh=False,
        )
        assert set(cards.details) == {("avito", "100001"), ("avito", "100003")}
        car = cards.details["avito", "100003"]
        assert (await confirm_offer_location(car, "Москва", None)).city == "Москва"
        with pytest.raises(ListingExcluded, match="Город"):
            await confirm_offer_location(car, "Казань", None)
        assert car.extra["seller_type"] == "business"
        assert car.price == 10_500_000
        assert car.published_at and car.power_hp == 279 and car.color == "black"
        assert car.extra["equipment_display"] == "Люкс"
        assert car.extra["vehicle_condition"] == "new"
        assert car.extra["listing_in_stock"] is True
        assert "Обогрев руля" in car.equipment and "На гарантии" not in car.equipment
        assert car.photos == [
            "https://10.img.avito.st/image/1/a",
            "https://10.img.avito.st/image/1/b",
        ]
        confirmed = await cards.price_snapshot(list(cards.details.values()), diagnostics)
        assert confirmed == {("avito", "100003")}
        assert cards.details["avito", "100003"].price == 10_750_000
        other = factory("avito")
        await other.search(filters)
        with pytest.raises(ProviderAccessRestricted):
            await other.get_listing("100003")
        assert sorted(searches) == [("cheapest", 30), ("newest", 20)]
        assert [len(batch) for batch in batches] == [3, 2]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("price_text", "от 10 500 000 ₽"),
        ("price_text", "10 400 000 ₽"),
        ("price_text", ""),
        ("description", "Автомобиля в наличии нет."),
        ("is_active", False),
        ("address", ""),
        ("has_full_details", False),
        ("badges", "Под заказ"),
        ("description", "Автомобиль в пути. Другие автомобили в наличии."),
        ("description", "Переуступка лизинга. Автомобиль в наличии."),
        ("description", "Доставка по России"),
        ("avito_url", _URL + "199999"),
        ("scraped_at", (datetime.now(UTC) - timedelta(minutes=11)).isoformat()),
    ],
)
async def test_unconfirmed_card_cannot_supply_price(field: str, value: str | bool) -> None:
    """Исключает недостоверные данные, даже если исходная поисковая цена доступна."""
    settings = Settings(apify_token=SecretStr("offline-test"))

    def respond(request: httpx.Request) -> httpx.Response:
        """Меняет один существенный признак карточки при проверке."""
        if "dami_studio" in request.url.path:
            return httpx.Response(200, json=[_ad(100001)])
        return httpx.Response(200, json=[{**_detail(100001), field: value}])

    async with httpx.AsyncClient(
        base_url=str(settings.apify_api_url),
        transport=httpx.MockTransport(respond),
    ) as client:
        provider = get_provider("avito", apify=ApifyAvito(settings, client))
        await provider.search(
            CarSearchFilters(brand="Toyota", model="Land Cruiser Prado", search_in_stock=True),
        )
        with pytest.raises(InvalidListing):
            await provider.get_listing("100001")


@pytest.mark.parametrize("reason", ["missing", "no_address", "no_stock", "partial", "no_photos"])
async def test_only_incomplete_cards_are_opened_directly(reason: str) -> None:
    """Дочитывает одну ссылку, сохраняя отказы по цене и статусу из того же ответа."""
    settings = Settings(apify_token=SecretStr("offline-test"))
    opened: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Отдаёт полную, неполную, закрытую и условно оценённую карточки."""
        if "dami_studio" in request.url.path:
            return httpx.Response(200, json=[_ad(i) for i in range(100001, 100005)])
        rows = [
            _detail(100001),
            {**_detail(100003), "is_closed": True},
            {**_detail(100004), "price_text": "от 10 500 000 ₽"},
        ]
        if reason != "missing":
            changes: dict[str, dict[str, str | bool]] = {
                "no_address": {"address": ""},
                "no_stock": {"description": "Уточняйте у менеджера"},
                "partial": {"has_full_details": False},
                "no_photos": {"image_urls": ""},
            }
            rows.append({**_detail(100002), **changes[reason]})
        return httpx.Response(200, json=rows)

    async def direct(url: str) -> CarListing:
        """Возвращает цену непосредственно с Авито, отличную от цены поиска."""
        opened.append(url)
        return CarListing(
            source="avito",
            external_id="100002",
            source_url=url,
            brand="Toyota",
            model="Land Cruiser Prado",
            year=2026,
            price=Decimal(10_800_000),
            currency="RUB",
            country="RU",
            description_original="Автомобиль в наличии",
            extra={"avito_listing_address": "Москва"},
        )

    async with httpx.AsyncClient(
        base_url=str(settings.apify_api_url),
        transport=httpx.MockTransport(respond),
    ) as client:
        provider = ApifySearchProvider(ApifyAvito(settings, client), direct)
        filters = CarSearchFilters(
            brand="Toyota",
            model="Land Cruiser Prado",
            search_in_stock=True,
        )
        cars = await provider.search(filters)
        details = await provider.get_listings([car.external_id for car in cars])
        assert opened == [_URL + "100002"]
        first, second = details["100001"], details["100002"]
        assert isinstance(first, CarListing) and first.price == 10_500_000
        assert isinstance(second, CarListing) and second.price == 10_800_000
        assert isinstance(details["100003"], ListingExcluded)
        assert isinstance(details["100004"], ListingExcluded)


async def test_failed_omkar_checks_direct_identity_and_limits_reads() -> None:
    """При сбое Omkar отбрасывает подмену, пропуски наличия и не открывает всю выдачу."""
    settings = Settings(apify_token=SecretStr("offline-test"))
    opened: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Возвращает найденные машины с одной явной отметкой наличия в конце."""
        if "dami_studio" in request.url.path:
            rows = [_ad(i) for i in range(100001, 100017)]
            return httpx.Response(200, json=[*rows[:-1], {**rows[-1], "badges": ["В наличии"]}])
        raise httpx.ReadTimeout("timeout", request=request)

    async def direct(url: str) -> CarListing:
        """Имитирует подмену ссылки и отсутствие подтверждения наличия."""
        key = url.rsplit("_", 1)[1]
        opened.append(key)
        return CarListing(
            source="avito",
            external_id=key,
            source_url=_URL + "199999" if key == "100001" else url,
            brand="Toyota",
            model="Land Cruiser Prado",
            year=2026,
            price=Decimal(10_600_000),
            currency="RUB",
            country="RU",
            description_original="" if key == "100002" else "Автомобиль в наличии",
            extra={"avito_listing_address": "Москва"},
        )

    async with httpx.AsyncClient(
        base_url=str(settings.apify_api_url),
        transport=httpx.MockTransport(respond),
    ) as client:
        provider = ApifySearchProvider(ApifyAvito(settings, client), direct)
        filters = CarSearchFilters(
            brand="Toyota",
            model="Land Cruiser Prado",
            search_in_stock=True,
            sort_by_price=True,
        )
        cars = await provider.search(filters)
        ids = [car.external_id for car in cars]
        assert len(ids) == 15 and "100016" in ids
        details = await provider.get_listings(ids)
        assert isinstance(details["100001"], ListingExcluded)
        assert isinstance(details["100002"], ListingExcluded)
        assert "100003" not in details
        fresh = await provider.get_listings(["100003", "100004"])
        assert isinstance(fresh["100003"], CarListing)
        assert not await provider.get_listings(ids)
        assert len(opened) == 4


@pytest.mark.usefixtures("offline_engine_catalog")
async def test_mail_offer_rechecks_price(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проводит разобранную заявку до КП с новой ценой без браузера и внешнего анализа."""
    prices = iter((10_500_000, 10_700_000))

    def respond(request: httpx.Request) -> httpx.Response:
        """Подставляет изменение цены при повторном открытии той же карточки."""
        if "dami_studio" in request.url.path:
            payload = json.loads(request.content)
            assert payload["query"] == "Toyota Land Cruiser Prado"
            fuel = "Бензин" if payload["sort"] == "cheapest" else "Бензин, Гибрид"
            assert payload["avitoFilters"] == [
                "Год выпуска: 2026-2026",
                f"Тип двигателя: {fuel}",
            ]
            return httpx.Response(200, json=[_ad(100001)])
        price = next(prices)
        row = {**_detail(100001), "price": price, "price_text": f"{price} ₽"}
        row["specs"] = f'{row["specs"]} | Поколение: 250 (2023—2026)'
        return httpx.Response(200, json=[row])

    monkeypatch.setattr(
        "app.services.leasing_workflow.analyze_listing",
        AsyncMock(side_effect=lambda car, client: (car, VatStatus.UNKNOWN)),
    )
    monkeypatch.setattr(
        "app.services.leasing_workflow.prepare_reviewed_photos",
        AsyncMock(return_value=[b"photo"]),
    )
    monkeypatch.setattr("app.services.leasing_workflow.render_offer", lambda *args: b"pdf")
    settings = Settings(
        enabled_providers="avito",
        avito_mail_search="apify",
        apify_token=SecretStr("offline-test"),
    )
    filters = CarSearchFilters(
        brand="Toyota",
        model="Land Cruiser Prado",
        year_from=2026,
        year_to=2026,
        fuel_type="petrol",
        vehicle_condition="new",
        search_request="Toyota Land Cruiser Prado 250 Series, 2026, новый, бензин",
        city="Москва",
    )
    async with httpx.AsyncClient(
        base_url=str(settings.apify_api_url),
        transport=httpx.MockTransport(respond),
    ) as client:
        offer = await prepare_offer(
            filters,
            settings,
            Decimal(0),
            Markup(Decimal(0), Decimal(0)),
            provider_factory=partial(get_provider, apify=ApifyAvito(settings, client)),
        )
    assert offer and offer.pdf
    assert offer.listing_url == _URL + "100001"
    assert offer.listing_city == "Москва"
    assert offer.listing_price_rub == offer.price_rub == 10_700_000
