"""Проверки почтового поиска Авито с локальными ответами вместо внешнего сайта."""

import asyncio
import json
import os
from collections.abc import Callable
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from app.core.config import Settings
from app.domain.errors import InvalidListing
from app.domain.schemas import CarListing, CarSearchFilters
from app.infra.container import ApplicationProvider
from app.llm.leasing import EmailSearchRequest
from app.mail.worker import MailProcessing, MailWorkerProvider
from app.parsers.avito import build_search_url, is_search_destination
from app.providers.avito import AvitoAccessRestricted, AvitoBrowser, AvitoProvider
from app.providers.avito_check.results import CheckResult
from app.providers.avito_check.solver import AvitoCheck
from app.providers.avito_filters import avito_form_fields
from app.providers.base import ProviderRequestRejected, ProviderUnavailable
from app.providers.registry import get_provider
from app.services.leasing_selection import LeasingCandidate, VatStatus
from app.services.leasing_workflow import PreparedOffer, prepare_offer
from app.services.offer_progress import OfferStage, ProviderProgress
from dishka import make_async_container
from patchright.sync_api import Page, Route
from pydantic import SecretStr
from scrapling import Selector
from scrapling.engines.toolbelt.custom import Response
from scrapling.fetchers import StealthySession
from test_avito import CARD, URL, mock_browser_session

ITEM = f"""
<div data-marker="item" data-item-id="8219686430">
  <a data-marker="item-title" href="{urlsplit(URL).path}?context=abc">
    <h2>Aston Martin DBX 4.0 AT, 2026, 50 км</h2>
  </a>
  <meta itemprop="price" content="41000000">
  <span data-marker="item-address">Москва</span>
  <span data-marker="item-date">Сегодня</span>
</div>
"""


def _filtered_catalog(city: str, item_id: str) -> str:
    """Моделирует отложенное обновление выдачи и рекомендации за пределами города."""
    item = (
        ITEM.replace("8219686430", item_id)
        .replace("Aston Martin DBX", "Mercedes-Benz S-Класс W223")
        .replace("item-address", "item-location")
        .replace("Москва", city + ", Центр")
        .replace("Сегодня", "")
    )
    recommendation = item.replace(item_id, "8219686439").replace(
        'item-date"></span>',
        'item-date">Сегодня</span>',
    )
    return f"""
        <input data-marker="params[110000]/multiselect-outline-input/input" value="Mercedes-Benz">
        <input data-marker="hierarchy-multiselect/toggle-params[110005]" value="W223/V223 (2020)">
        <input id="km" data-marker="params[2687]-to/input" onchange="update()">
        <label data-marker="params[697]/option(8856)">Кроме битых
            <input id="damage" type="radio" onchange="update()"></label>
        <label data-marker="params[130109]/option(3075828)">В наличии
            <input id="stock" type="radio" onchange="update()"></label>
        <button id="black" role="checkbox" aria-checked="false"
            onclick="this.setAttribute('aria-checked','true');update()">Чёрный</button>
        <button data-marker="sort/title" id="sort">По умолчанию</button>
        <button data-marker="sort/custom-option(1)"
            onclick="sort.innerText='Дешевле';update()">Дешевле</button>
        <span data-marker="page-title/count">2</span>
        <div data-marker="catalog-serp" id="results"></div>
        {recommendation}
        <a data-marker="pagination-button/nextPage" href="?p=2">Далее</a>
        <script>
        let revision = 0;
        const city = location.pathname.split('/')[1];
        const model = '/' + city + '/avtomobili/mercedes-benz/s-klass/';
        history.replaceState(null, '', model + 'w223-ASgBAg?f=initial');
        async function update() {{
            const response = await fetch('/web/1/js/items?revision=' + (++revision));
            await response.json();
            const color = black.getAttribute('aria-checked') === 'true';
            const suffix = color ? 'color/chernyy' : 'w223';
            if (km.value === '1000' && stock.checked && damage.checked &&
                color && sort.innerText === 'Дешевле') {{
                results.innerHTML = {json.dumps(item)};
            }}
            history.replaceState(null, '', model + suffix + '-ASgBAg?f=' + revision);
        }}
        </script>
    """


def test_extended_avito_form() -> None:
    """Сохраняет альтернативы топлива и цвета, границы года и номинальный объём мотора."""
    filters = CarSearchFilters(
        brand="Mercedes-Benz S-Class W223",
        year_from=2024,
        year_to=2026,
        search_colors=["black", "white"],
        nominal_engine_volume_cm3=3000,
        power_hp=Decimal(300),
        drive="full",
        fuel_type="petrol",
        transmission="automatic",
        body_type="седан",
        steering_wheel="left",
    )
    fields = avito_form_fields(filters)
    assert {field.value for field in fields if field.kind == "checkbox"} == {
        "Полный",
        "Бензин",
        "Гибрид",
        "Автоматическая",
    }
    assert [field.value for field in fields if field.kind == "color"] == ["Чёрный", "Белый"]
    assert [field.value for field in fields if field.kind == "volume"] == ["3.0 л", "3.0 л"]
    assert [field.value for field in fields if field.kind == "number"] == ["2024", "2026", "300"]
    strict = filters.model_copy(update={"preferences": "без гибридов", "search_colors": []})
    assert not any(
        field.value == "Гибрид" or field.kind == "color" for field in avito_form_fields(strict)
    )


@pytest.mark.parametrize(
    ("model", "generation", "accepted"),
    [
        ("S-класс", "W223/V223 (2020—2026)", True),
        ("E-класс", "W223/V223 (2020—2026)", False),
        ("S-класс", "W222", False),
        ("", "W223", False),
    ],
)
def test_filtered_catalog_keeps_selected_model(
    model: str,
    generation: str,
    accepted: bool,
) -> None:
    """Дизель и привод в адресе не должны скрывать смену машины или региона."""
    origin = build_search_url(
        CarSearchFilters(brand="Mercedes-Benz S-Класс W223", sort_by_price=True),
        city_slug="moskva",
    )
    target = "https://www.avito.ru/moskva/avtomobili/mercedes-benz/dizel/polnyy_privod-ASgBAg?f=x"
    page = Selector(f"""
        <input data-marker="params[110000]/multiselect-outline-input/input" value="Mercedes-Benz">
        <input data-marker="params[110001]/multiselect-outline-input/input" value="{model}">
        <input data-marker="hierarchy-multiselect/toggle-params[110005]" value="{generation}">
    """)
    assert not is_search_destination(origin, target, page=page)
    assert is_search_destination(origin, target, page=page, filtered=True) is accepted
    wrong_city = target.replace("moskva", "samara")
    assert not is_search_destination(origin, wrong_city, page=page, filtered=True)


@pytest.mark.usefixtures("offline_engine_catalog")
@pytest.mark.parametrize("use_apify", [False, True])
async def test_mail_offer_refreshes_avito_price(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    use_apify: bool,
) -> None:
    """Цена КП и ссылка должны происходить из перепроверенной карточки выбранной машины."""
    monkeypatch.chdir(tmp_path)
    settings = Settings(
        enabled_providers="avito",
        avito_mail_search="apify" if use_apify else "browser",
        apify_token=SecretStr("offline-test"),
        avito_browser_profile_path=tmp_path / "profile",
    )
    filters = CarSearchFilters(
        brand="Aston Martin DBX",
        city="Москва",
        year_from=2026,
        price_max=Decimal(45000000),
        currency="RUB",
    )
    cards = iter([CARD, CARD.replace("43046600", "45000000")])
    progress: list[ProviderProgress] = []

    async def api(request: httpx.Request) -> httpx.Response:
        """Проверяет границу платного поиска и отдаёт начальную цену объявления."""
        assert use_apify
        assert (
            request.url.path
            == "/v2/actors/dami_studio~avito-listings-scraper/run-sync-get-dataset-items"
        )
        assert request.headers["authorization"] == "Bearer offline-test"
        assert "offline-test" not in str(request.url)
        assert request.url.params["maxTotalChargeUsd"] == "0.04"
        payload = json.loads(request.content)
        assert payload["query"] == "Aston Martin DBX"
        assert payload["region"] == ["москва"]
        assert payload["maxPrice"] == 45000000
        assert payload["maxItems"] == 50
        assert "ответить клиенту" not in request.content.decode()
        return httpx.Response(
            200,
            json=[
                {
                    "listingId": "8219686430",
                    "title": "Aston Martin DBX 4.0 AT, 2026, 50 км",
                    "url": URL,
                    "location": "Москва",
                    "price": 41000000,
                    "currency": "RUB",
                    "publishedAt": datetime.now(UTC).isoformat(),
                }
            ],
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", staticmethod(api))

    def fetch(url: str, **kwargs: object) -> Response:
        """Отдаёт общедоступную выдачу города и два состояния карточки."""
        if url == URL:
            html = next(cards)
        else:
            assert not use_apify
            parts = urlsplit(url)
            assert parts.path.startswith("/moskva/avtomobili/aston_martin/dbx-ASg")
            assert parse_qs(parts.query) == {"s": ["1"]}
            url = url + "&cd=1"
            expensive = ITEM.replace("8219686430", "8219686431").replace("41000000", "46000000")
            html = expensive + ITEM
        return Response(url, html, 200, "", {}, {}, {})

    async def report(stage: OfferStage, providers: ProviderProgress | None) -> None:
        """Сохраняет видимые пользователю статусы поиска."""
        if providers:
            progress.append(providers)

    async def analyze(listing: CarListing, client: object) -> tuple[CarListing, VatStatus]:
        """Оставляет подтверждённые в карточке данные без изменений."""
        return listing, VatStatus.UNKNOWN

    def render(candidate: LeasingCandidate, total: Decimal, images: list[bytes]) -> bytes:
        """Возвращает в документе цену выбранной карточки."""
        return str(candidate.listing.price).encode()

    mock_browser_session(monkeypatch, ITEM).return_value.fetch.side_effect = fetch
    monkeypatch.setattr(
        "app.services.leasing_workflow.extract_request",
        AsyncMock(return_value=filters),
    )
    monkeypatch.setattr("app.services.leasing_workflow.analyze_listing", analyze)
    monkeypatch.setattr(
        "app.services.leasing_workflow.prepare_reviewed_photos",
        AsyncMock(return_value=[b"photo"]),
    )
    monkeypatch.setattr("app.services.leasing_workflow.render_offer", render)
    monkeypatch.setattr("app.infra.container.get_settings", lambda: settings)
    monkeypatch.setenv("QUOTE_DATABASE_URL", "postgresql://localhost/test")
    monkeypatch.setenv("LEASING_MARKUP_RUB", "0")
    async with make_async_container(ApplicationProvider(), MailWorkerProvider()) as scope:
        processing = await scope.get(MailProcessing)
        offer = await prepare_offer(
            EmailSearchRequest("Aston Martin DBX", "Москва, 2026, ответить клиенту"),
            processing.settings,
            Decimal(0),
            Decimal(0),
            provider_factory=processing.provider_factory,
            report_progress=report,
        )
    assert offer == PreparedOffer(b"45000000", URL)
    assert progress == [{"avito": "searching"}, {"avito": "done"}]


@pytest.mark.parametrize(
    ("destination", "accepted"),
    [
        ("all/avtomobili?f=ASgBAg&q=Mercedes-Benz+S-Class+Long+223", True),
        ("all/avtomobili?q=Mercedes-Benz+S-Class+Long+223&s=2", False),
        ("all/avtomobili?q=Mercedes-Benz+S-Class+Long+223&p=2", False),
        ("all/avtomobili?q=Mercedes-Benz+S-Class+Long+222", False),
        ("all/avtomobili?f=ASgBAg", False),
        ("moskva/avtomobili?q=Mercedes-Benz+S-Class+Long+223", False),
        ("rossiya/avtomobili?q=Mercedes-Benz+S-Class+Long+223", False),
    ],
)
def test_avito_national_redirect_without_sort(destination: str, accepted: bool) -> None:
    """Разрешает потерю сортировки при смене /rossiya на /all только для той же выдачи."""
    origin = "https://www.avito.ru/rossiya/avtomobili?q=Mercedes-Benz+S-Class+Long+223&s=1"
    assert is_search_destination(origin, "https://www.avito.ru/" + destination) is accepted


@pytest.mark.parametrize(
    ("catalog", "accepted"),
    [
        ("mercedes-benz/s-klass/w223-ASgBAg?context=abc&f=ASgBAg", True),
        ("mercedes-benz/s-klass/w223-ASgBAg?cd=1&f=ASgBAg", True),
        ("mercedes-benz/s-klass/w223?s=1", True),
        ("mercedes-benz/s-klass-ASgBAg?q=Mercedes-Benz+S-Класс+W223", True),
        ("mercedes-benz/s-klass/w222-ASgBAg", False),
        ("mercedes-benz/e-klass/w223-ASgBAg", False),
        ("mercedes-benz/s-klass-ASgBAg", False),
        ("mercedes-benz/s-klass/w223-ASgBAg?s=2", False),
        ("mercedes-benz/s-klass/w223-ASgBAg?p=2", False),
        ("mercedes-benz/s-klass/w223-ASgBAg?q=Mercedes-Benz+S-Класс+W222", False),
        ("mercedes-benz/s-klass-ASgBAg/w222?q=Mercedes-Benz+S-Класс+W223", False),
    ],
)
def test_avito_generation_redirect(catalog: str, accepted: bool) -> None:
    """Каталог W223 заменяет текст запроса только при совпадении модели и поколения."""
    origin = build_search_url(
        CarSearchFilters(brand="Mercedes-Benz", model="S-Class W223", sort_by_price=True),
    )
    target = "https://www.avito.ru/all/avtomobili/" + catalog
    assert is_search_destination(origin, target) is accepted


@pytest.mark.parametrize(
    ("name", "catalog", "accepted"),
    [
        ("BMW 5-Series G60", "bmw/5_seriya/g60_2023_2023", True),
        ("BMW 5-Series G60", "bmw/5_seriya/g30_2016_2020", False),
        ("BMW X5 G05", "bmw/x5/g05", True),
        ("Audi Q7 4M", "audi/q7/4m", True),
        ("Audi Q7 4M", "audi/q8/4m", False),
        ("Toyota Land Cruiser 300", "toyota/land_cruiser/300", True),
        ("Toyota Land Cruiser 300", "toyota/land_cruiser/200", False),
    ],
)
def test_catalog_generation_keeps_model(name: str, catalog: str, accepted: bool) -> None:
    """Код кузова и годы выпуска в адресе не разрешают сменить поколение или модель."""
    origin = build_search_url(CarSearchFilters(brand=name, sort_by_price=True))
    target = f"https://www.avito.ru/all/avtomobili/{catalog}-ASgBAg?f=ASgBAg"
    assert is_search_destination(origin, target) is accepted


@pytest.mark.parametrize(
    ("name", "path", "selected", "accepted"),
    [
        (
            "Mercedes-Benz S-Class W223",
            "mercedes-benz/s-klass",
            "W223/V223 (2020—2026), W223/V223 рестайлинг (2026—2026)",
            True,
        ),
        ("Mercedes-Benz S-Class W223", "mercedes-benz/s-klass", "W222, W223/V223", False),
        ("Mercedes-Benz S-Class W223", "mercedes-benz/s-klass", "W2230", False),
        ("Mercedes-Benz S-Class W223", "mercedes-benz/s-klass", "", False),
        ("Audi Q7 4M", "audi/q7", "4M (2015—2020), 4M рестайлинг 2 (2024—2026)", True),
        ("Toyota Land Cruiser 300", "toyota/land_cruiser", "300 (2021—2026)", True),
        ("Toyota Land Cruiser 300", "toyota/land_cruiser", "200 (2007—2021)", False),
    ],
)
def test_avito_generation_in_active_filter(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    path: str,
    selected: str,
    accepted: bool,
) -> None:
    """Сокращённый адрес можно открыть, но выдачу подтверждает только выбранное поколение."""
    origin = build_search_url(CarSearchFilters(brand=name, sort_by_price=True), prefer_catalog=True)
    target = f"https://www.avito.ru/all/avtomobili/{path}-ASgBAg?f=ASgBAg"
    assert is_search_destination(origin, target, navigation=True)
    assert not is_search_destination(origin, target)
    html = ITEM.replace("Aston Martin DBX", name)
    if selected:
        marker = "hierarchy-multiselect/toggle-params[110005]"
        html += f'<input data-marker="{marker}" value="{selected}">'
    session = mock_browser_session(monkeypatch, html).return_value
    session.fetch.return_value = Response(target, html, 200, "", {}, {}, {})
    browser = AvitoBrowser(Settings(avito_proxy_server=""))
    if accepted:
        assert len(browser.fetch_search(origin).listings) == 1
    else:
        with pytest.raises(ProviderRequestRejected):
            browser.fetch_search(origin)


@pytest.mark.parametrize(
    ("destination", "accepted"),
    [
        ("www.avito.ru/moskva/avtomobili/?p=2&cd=1&s=1&q=BMW%20X5", True),
        ("www.avito.ru/moskva/avtomobili/bmw/x5-ASgBAg?p=2&s=1", True),
        ("www.avito.ru/moskva/avtomobili/bmw/x5?q=bmw+x5&s=1&p=2", True),
        ("www.avito.ru.example.org/moskva/avtomobili?q=BMW+X5&s=1&p=2", False),
        ("www.avito.ru/samara/avtomobili?q=BMW+X5&s=1&p=2", False),
        ("www.avito.ru/all/avtomobili/bmw/x5-ASgBAg?p=2&s=1", False),
        ("www.avito.ru/moskva/avtomobili/bmw/x3?q=BMW+X5&s=1&p=2", False),
        ("www.avito.ru/moskva/avtomobili/bmw/x5?p=1&s=1", False),
        ("www.avito.ru/moskva/avtomobili/bmw/x5?p=2&s=2", False),
        ("www.avito.ru/moskva/avtomobili?p=2&s=1", False),
        ("www.avito.ru/moskva/avtomobili?q=BMW+X5&q=BMW+X3&p=2&s=1", False),
        ("www.avito.ru/moskva/avtomobili/bmw_x5_123456789?q=BMW+X5&s=1&p=2", False),
        ("www.avito.ru/moskva/avtomobili/../login?q=BMW+X5&s=1&p=2", False),
    ],
)
def test_search_redirect_keeps_request(destination: str, accepted: bool) -> None:
    """Канонизация выдачи не должна подменять площадку, машину или страницу."""
    url = "https://www.avito.ru/moskva/avtomobili?q=BMW+X5&s=1&p=2"
    assert is_search_destination(url, "https://" + destination) is accepted


@pytest.mark.skipif(not os.getenv("TEST_PROFILE_CHROMIUM"), reason="Нужен тестовый Chromium")
@pytest.mark.parametrize("headless", [True, False])
async def test_avito_search_to_card_in_chromium(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    headless: bool,
) -> None:
    """Дожидается двух переходов и отложенной выдачи, открывает карточки в том же профиле."""
    monkeypatch.setenv("SCRAPLING_EXECUTABLE_PATH", os.environ["TEST_PROFILE_CHROMIUM"])
    open_session = AvitoBrowser.get_or_open_session
    second_url = URL.replace("8219686430", "8219686431")
    cards = {
        URL: CARD,
        second_url: CARD.replace(URL, second_url).replace("43046600", "45000000"),
    }
    results = ITEM + ITEM.replace("8219686430", "8219686431")
    dbx = build_search_url(CarSearchFilters(brand="Aston Martin DBX"), prefer_catalog=True)
    x5 = build_search_url(CarSearchFilters(brand="BMW X5"), prefer_catalog=True)
    generation = CarSearchFilters(brand="BMW X5 G05", sort_by_price=True)
    filtered = CarSearchFilters(
        brand="Mercedes-Benz S-Класс W223",
        city="Москва, Санкт-Петербург",
        sort_by_price=True,
        search_in_stock=True,
        search_no_damage=True,
        search_colors=["black"],
        search_max_mileage_km=1000,
        search_recent_days=14,
    )
    cities = {
        build_search_url(filtered, city_slug="moskva"): _filtered_catalog("Москва", "8219686432"),
        build_search_url(filtered, city_slug="sankt-peterburg"): _filtered_catalog(
            "Санкт-Петербург",
            "8219686433",
        ),
    }
    canonicalize = """
        <script>
          history.replaceState(null, '', location.pathname + '?cd=1');
        </script>
    """

    def serve(route: Route) -> None:
        """Отдаёт карточки только при наличии cookie выдачи и блокирует остальную сеть."""
        url = route.request.url
        if url in cards and route.request.header_value("cookie") == "search=ok":
            body = cards[url]
        elif url in cities:
            body = cities[url]
        elif urlsplit(url).path == "/web/1/js/items":
            items = [
                {
                    "id": item_id,
                    "allowTimeStamp": int(
                        (datetime.now(UTC) - timedelta(days=days)).timestamp() * 1000
                    ),
                }
                for item_id, days in ((8219686432, 10), (8219686433, 5))
            ]
            route.fulfill(status=200, json={"catalog": {"items": items}})
            return
        elif url == dbx:
            if not headless:
                route.fulfill(
                    status=439,
                    content_type="text/html; charset=utf-8",
                    body=(
                        "<script>setTimeout(() => "
                        "location.replace(location.href + '?cd=1'), 900)</script>"
                    ),
                )
                return
            body = results + canonicalize
        elif url == dbx + "?cd=1":
            body = """
                <title>Доступ ограничен</title>
                <p>Проверка пройдена, перенаправление…</p>
                <script>setTimeout(() => location.replace(location.href + '&ready=1'), 1800)</script>
            """
        elif url == dbx + "?cd=1&ready=1":
            body = f"""
                <img src="/pending.jpg">
                <div id="loading">Загрузка...</div>
                <script>
                  setTimeout(() => {{
                    document.getElementById('loading').outerHTML = {json.dumps(results)};
                  }}, 500);
                </script>
                {canonicalize}
            """
        elif url == "https://www.avito.ru/pending.jpg":
            # Оставляем ресурс без ответа до закрытия вкладки. Событие load не наступит.
            return
        elif url == build_search_url(generation):
            body = """
                <h1>Ничего не найдено</h1>
                <script>
                  history.replaceState(null, '', '/all/avtomobili/bmw/x5-ASgBAg?f=ASgBAg');
                  setTimeout(() => {
                    const input = document.createElement('input');
                    input.dataset.marker = 'hierarchy-multiselect/toggle-params[110005]';
                    input.setAttribute('value', 'G05 (2018—2023), G05 рестайлинг (2023—2026)');
                    document.body.appendChild(input);
                  }, 700);
                </script>
            """
        elif url == x5:
            route.fulfill(
                status=200 if headless else 429,
                content_type="text/html; charset=utf-8",
                body=(
                    "<p>Нужна небольшая проверка</p><h1>Ничего не найдено</h1>"
                    if headless
                    else "<button>Пройти проверку</button>"
                ),
            )
            return
        else:
            route.abort()
            return
        route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            headers={"Set-Cookie": "search=ok; Path=/; Secure"},
            body=body,
        )

    def offline_session(self: AvitoBrowser, *, require_visible: bool = False) -> StealthySession:
        """Подменяет сеть до открытия первого документа независимо от режима браузера."""
        starting = self.session is None
        session = open_session(self, require_visible=require_visible)
        if starting:
            assert session.context is not None
            session.context.route("**/*", serve)
        return session

    monkeypatch.setattr(AvitoBrowser, "get_or_open_session", offline_session)
    settings = Settings(
        browser_headless=headless,
        avito_proxy_server="",
        avito_browser_profile_path=tmp_path,
        avito_session_idle_seconds=300,
    )
    async with aclosing(AvitoProvider(settings)) as browser:
        browser.browser.check_access = AvitoCheck(
            puzzle_timeout_ms=500,
            verification_result_timeout_ms=500,
        )
        provider = get_provider("avito", avito=browser)
        listings = await provider.search(CarSearchFilters(brand="Aston Martin DBX"))
        assert browser.browser.check_statistics.counts == (
            {} if headless else {CheckResult.SUCCESS: 1}
        )
        details = [await provider.get_listing(car.external_id) for car in listings]
        assert [(car.source_url, car.price) for car in details] == [
            (URL, 43046600),
            (second_url, 45000000),
        ]
        assert await provider.search(generation) == []
        cars = await provider.search(filtered)
        assert [(car.external_id, car.city) for car in cars] == [
            ("8219686432", "Москва"),
            ("8219686433", "Санкт-Петербург"),
        ]
        # При явном запросе подтверждения не расходуем 20 секунд на ожидание перехода.
        with pytest.raises(AvitoAccessRestricted) as error:
            async with asyncio.timeout(10):
                await provider.search(CarSearchFilters(brand="BMW X5"))
        assert error.value.status_code == (200 if headless else 429)
        failure = CheckResult.REJECTED if headless else CheckResult.TIMEOUT
        assert browser.browser.check_statistics.counts[failure] == 1


async def test_search_puzzle_continues_in_same_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Пазл на выдаче проходится в открытом профиле, сеанс используется дальше."""
    factory = mock_browser_session(monkeypatch, ITEM)
    session = factory.return_value
    tab = MagicMock(spec=Page)
    checks: list[bool] = []

    def check_page(page: Page, *, search: bool = False) -> CheckResult:
        """Отмечает этапы и успешно завершает проверку выдачи."""
        assert page is tab
        checks.append(search)
        return CheckResult.SUCCESS

    monkeypatch.setattr(AvitoCheck, "check_page", MagicMock(side_effect=check_page))
    monkeypatch.setattr(AvitoCheck, "is_search_restricted", MagicMock(return_value=True))
    monkeypatch.setattr(AvitoCheck, "is_check_required", MagicMock(return_value=True))

    def fetch(url: str, *, page_action: Callable[[Page], None]) -> Response:
        """Отдаёт выдачу после проверки во вкладке и карточку из того же сеанса."""
        if url != URL:
            tab.url = url
            page_action(tab)
            return Response(url, ITEM, 200, "", {}, {}, {})
        return Response(url, CARD, 200, "", {}, {}, {})

    session.fetch.side_effect = fetch
    settings = Settings(
        browser_headless=False,
        avito_browser_profile_path=tmp_path,
        avito_session_idle_seconds=300,
    )
    async with aclosing(AvitoProvider(settings)) as browser:
        provider = get_provider("avito", avito=browser)
        listings = await provider.search(CarSearchFilters(brand="Aston Martin DBX"))
        assert [(car.external_id, car.price) for car in listings] == [
            ("8219686430", Decimal("41000000")),
        ]
        assert await provider.get_listing(listings[0].external_id) is not None
        assert checks == [False, True]
        tab.goto.assert_called_once()
        factory.assert_called_once()
        session.close.assert_not_called()
        assert browser.browser.check_statistics.counts == {CheckResult.SUCCESS: 1}


async def test_avito_search_filters_pages_and_isolates_links(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Отсекает чужие ссылки, повторы и неподходящие машины до загрузки подробностей."""
    pages = {
        "1": (
            ITEM.replace("8219686430", "8219686431").replace("2026", "2020")
            + ITEM.replace("8219686430", "8219686432").replace("50 км", "25 000 км")
            + ITEM.replace("8219686430", "8219686433").replace("DBX", "Vantage")
            + ITEM.replace("8219686430", "8219686434").replace("Сегодня", "50 дней назад")
            + ITEM.replace("8219686430", "8219686436").replace("Сегодня", "")
            + ITEM.replace("8219686430", "8219686435").replace('href="/', 'href="https://bad.ru/')
            + '<a data-marker="pagination-button/nextPage" href="?p=2">Далее</a>'
        ),
        "2": ITEM + ITEM,
    }

    def fetch(url: str, **kwargs: object) -> Response:
        """Выбирает локальную страницу по номеру в URL."""
        number = parse_qs(urlsplit(url).query).get("p", ["1"])[0]
        return Response(url, pages[number], 200, "", {}, {}, {})

    mock_browser_session(monkeypatch, ITEM).return_value.fetch.side_effect = fetch
    filters = CarSearchFilters(
        brand="Aston Martin DBX",
        year_from=2026,
        search_max_mileage_km=1000,
        search_recent_days=30,
    )
    async with aclosing(AvitoProvider(Settings(avito_browser_profile_path=tmp_path))) as browser:
        provider = get_provider("avito", avito=browser)
        listings = await provider.search(filters)
        assert [(car.source_url, car.price, car.mileage_km) for car in listings] == [
            (URL, 41000000, 50),
        ]
        other = get_provider("avito", avito=browser)
        with pytest.raises(InvalidListing):
            await other.get_listing("8219686430")


@pytest.mark.parametrize(
    ("html", "status", "error"),
    [
        ("<h1>Ничего не найдено</h1>" + ITEM, 200, None),
        ("<title>Доступ ограничен</title>", 200, AvitoAccessRestricted),
        ("<h1>Ничего не найдено</h1>", 429, AvitoAccessRestricted),
        ("<main>Изменённая разметка</main>", 200, ProviderUnavailable),
    ],
)
async def test_empty_avito_search_requires_confirmation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    html: str,
    status: int,
    error: type[ProviderUnavailable] | None,
) -> None:
    """Не принимает блокировку или ошибку разбора за отсутствие предложений."""
    session: MagicMock = mock_browser_session(monkeypatch, html).return_value
    session.fetch.side_effect = lambda url, **kwargs: Response(url, html, status, "", {}, {}, {})
    async with aclosing(AvitoProvider(Settings(avito_browser_profile_path=tmp_path))) as browser:
        provider = get_provider("avito", avito=browser)
        filters = CarSearchFilters(brand="BMW X5")
        if error is None:
            assert await provider.search(filters) == []
        else:
            with pytest.raises(error):
                await provider.search(filters)
