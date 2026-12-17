"""Проверки почтового поиска Авито с локальными ответами вместо внешнего сайта."""

import asyncio
import json
import os
from collections.abc import Callable
from contextlib import aclosing
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest
from app.core.config import Settings
from app.domain.errors import InvalidListing
from app.domain.schemas import CarListing, CarSearchFilters
from app.infra.container import ApplicationProvider
from app.llm.leasing import EmailSearchRequest
from app.mail.worker import MailProcessing, MailWorkerProvider
from app.parsers.avito import is_search_destination
from app.providers.avito import AvitoAccessRestricted, AvitoBrowser, AvitoProvider
from app.providers.avito_check.results import CheckResult
from app.providers.avito_check.solver import AvitoCheck
from app.providers.base import ProviderUnavailable
from app.providers.registry import get_provider
from app.services.leasing_selection import LeasingCandidate, VatStatus
from app.services.leasing_workflow import PreparedOffer, prepare_offer
from app.services.offer_progress import OfferStage, ProviderProgress
from dishka import make_async_container
from patchright.sync_api import Page, Route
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


@pytest.mark.usefixtures("offline_engine_catalog")
async def test_mail_offer_refreshes_avito_price(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Цена КП и ссылка должны происходить из перепроверенной карточки выбранной машины."""
    monkeypatch.chdir(tmp_path)
    settings = Settings(
        enabled_providers="avito",
        avito_browser_profile_path=tmp_path / "profile",
    )
    filters = CarSearchFilters(brand="Aston Martin DBX", city="Москва", year_from=2026)
    cards = iter([CARD, CARD.replace("43046600", "45000000")])
    progress: list[ProviderProgress] = []

    def fetch(url: str, **kwargs: object) -> Response:
        """Отдаёт общедоступную выдачу города и два состояния карточки."""
        if url == URL:
            html = next(cards)
        else:
            parts = urlsplit(url)
            assert parts.path == "/moskva/avtomobili"
            assert parse_qs(parts.query) == {"q": ["Aston Martin DBX"], "s": ["1"]}
            url = "https://www.avito.ru/moskva/avtomobili/aston_martin/dbx-ASgBAg?s=1&cd=1"
            html = ITEM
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
    canonicalize = """
        <script>
          history.replaceState(null, '', '/all/avtomobili/aston_martin/dbx-ASgBAg?cd=1');
        </script>
    """

    def serve(route: Route) -> None:
        """Отдаёт карточки только при наличии cookie выдачи и блокирует остальную сеть."""
        url = route.request.url
        if url in cards and route.request.header_value("cookie") == "search=ok":
            body = cards[url]
        elif url == "https://www.avito.ru/rossiya/avtomobili?q=Aston+Martin+DBX":
            if not headless:
                route.fulfill(
                    status=439,
                    content_type="text/html; charset=utf-8",
                    body=(
                        "<script>setTimeout(() => "
                        "location.replace(location.href + '&cd=1'), 900)</script>"
                    ),
                )
                return
            body = results + canonicalize
        elif url == "https://www.avito.ru/rossiya/avtomobili?q=Aston+Martin+DBX&cd=1":
            body = """
                <title>Доступ ограничен</title>
                <p>Проверка пройдена, перенаправление…</p>
                <script>setTimeout(() => location.replace(location.href + '&ready=1'), 1800)</script>
            """
        elif url == "https://www.avito.ru/rossiya/avtomobili?q=Aston+Martin+DBX&cd=1&ready=1":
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
        elif url == "https://www.avito.ru/rossiya/avtomobili?q=BMW+X5":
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
        if urlsplit(url).path.endswith("/avtomobili"):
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
