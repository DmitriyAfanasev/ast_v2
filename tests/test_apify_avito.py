"""Проверки платной выдачи через локальный транспорт без доступа к Apify."""

import json
from decimal import Decimal
from functools import partial

import httpx
import pytest
from app.core.config import Settings
from app.domain.schemas import CarSearchFilters
from app.providers.apify_avito import ApifyAvito
from app.providers.base import ProviderAccessRestricted, ProviderRequestRejected
from app.providers.registry import get_provider, request_providers
from pydantic import SecretStr


async def test_budget_and_local_filters_across_attempts() -> None:
    """Повторно фильтрует выдачу для того же письма и ограничивает платные запуски."""
    settings = Settings(apify_token=SecretStr("offline-test"), apify_avito_max_runs=1)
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
        assert calls == 1
        await request_providers(factory)("avito").search(extended)
        assert calls == 2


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
        assert calls == (0 if failure == "no_token" else 1)
