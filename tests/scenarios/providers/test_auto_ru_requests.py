import asyncio

import httpx
import pytest
from app.domain.schemas import CarSearchFilters
from app.providers.auto_ru import AutoRuProvider
from app.providers.base import ProviderAccessRestricted, ProviderUnavailable
from support.auto_ru import DETAIL_HTML, URL
from support.auto_ru_pages import SEARCH_HTML


def test_provider_single_fetch_filters_and_import() -> None:
    """Проверяет публичный маршрут поиска и импорт объявления по ID и URL."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Возвращает HTML списка или карточки без обращения к площадке."""
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=DETAIL_HTML if "/sale/" in request.url.path else SEARCH_HTML,
        )

    async def run() -> None:
        """Проверяет поиск и импорт через один экземпляр провайдера."""
        p = AutoRuProvider(transport=httpx.MockTransport(handler))
        cars = await p.search(
            CarSearchFilters(
                make="BMW",
                model="X5",
                year_min=2020,
                mileage_max=150000,
                fuel="diesel",
                transmission="automatic",
                price_max=8000000,
                currency="RUB",
            ),
        )
        assert len(cars) == 1 and len(requests) == 1
        search_url = requests[0].url
        assert search_url.host == "auto.ru"
        assert search_url.path == "/rossiya/cars/bmw/x5/all/transmission-automatic/engine-dizel/"
        assert dict(search_url.params) == {"with_discount": "false", "year_from": "2020"}
        assert (await p.get_listing(cars[0].external_id)).year == 2020
        assert (await p.get_listing_by_url(URL)).mileage_km == 141000
        assert await p.search(CarSearchFilters(year_min=2021)) == []
        assert await p.search(CarSearchFilters(budget_rub=1)) == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "status,html",
    [
        (403, ""),
        (429, ""),
        (302, ""),
        (200, "<title>Captcha</title>"),
        (200, "<html>layout changed</html>"),
    ],
)
def test_unavailable_stops(status, html):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            status,
            headers={"content-type": "text/html", "location": "https://evil.example"},
            text=html,
        )

    async def run():
        with pytest.raises(ProviderUnavailable):
            await AutoRuProvider(transport=httpx.MockTransport(handler)).search(CarSearchFilters())
        assert len(requests) == 1

    asyncio.run(run())


def test_http_captcha_redirect_is_reported_as_access_restriction():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(302, headers={"location": "https://auto.ru/tmgrdfrend/showcaptcha"})

    async def run():
        with pytest.raises(ProviderAccessRestricted, match="CAPTCHA"):
            await AutoRuProvider(transport=httpx.MockTransport(handler)).search(CarSearchFilters())
        assert len(requests) == 1

    asyncio.run(run())
