import asyncio
import socket
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from app.documents.offer import proposal_features
from app.infra.files import LocalFiles
from app.infra.listings import DirectListingProcessor, PinnedTransport
from app.providers.base import ProviderAccessRestricted
from app.providers.playwright_pages import AutoRuPage
from app.quotes.models import (
    QuoteError,
    Status,
)
from app.quotes.service import QuoteService
from support.auto_ru import DETAIL_HTML, URL
from support.quotes import MemoryQuotes


@pytest.mark.asyncio
async def test_pinned_transport_rejects_private_dns(monkeypatch):
    async def lookup(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    transport = PinnedTransport()
    try:
        with pytest.raises(httpx.RequestError):
            await transport.handle_async_request(httpx.Request("GET", "https://auto.ru/cars/"))
    finally:
        await transport.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("html", "message"),
    [
        (
            '<h1 class="CardHead__title">Volkswagen Teramont Pro II, 2026</h1>'
            '<div class="CardSold-uNgNP"><div class="CardSold__title-ThR29">'
            "Этот автомобиль уже продан</div></div>",
            "Автомобиль уже продан. Для КП выберите другое объявление.",
        ),
        (
            DETAIL_HTML + '<div class="CardSold__title-x">Этот автомобиль уже продан</div>',
            "Автомобиль уже продан. Для КП выберите другое объявление.",
        ),
        (
            '<div hidden><div class="CardSold__title-x">Этот автомобиль уже продан</div></div>'
            '<div class="CardDescriptionHTML-x">Этот автомобиль уже продан</div>',
            "Не удалось прочитать данные автомобиля на Авто.ру. "
            "Проверьте ссылку и доступность объявления.",
        ),
    ],
    ids=["sold", "sold-with-old-price", "unreadable"],
)
async def test_auto_ru_failure_in_quote_history(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    html: str,
    message: str,
) -> None:
    """Сохраняет причину отказа в заявке без автоматического повтора и создания PDF."""
    lookup = AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    page = AutoRuPage(html=html, catalog_specs={})
    monkeypatch.setattr("app.infra.listings.VisibleAutoRuLoader.load", AsyncMock(return_value=page))
    repo = MemoryQuotes()
    quote = await repo.create(URL, "auto_ru", include_company_details=True)
    service = QuoteService(repo, DirectListingProcessor(), LocalFiles(str(tmp_path)))
    await service.process(quote.id, 1)
    result = await repo.get(quote.id)
    assert result.status == Status.FAILED
    assert result.error == message
    assert result.result_key is None
    assert repo.outbox == [1]


@pytest.mark.asyncio
async def test_direct_auto_ru_quote_includes_catalog_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Передаёт опции из панели Auto.ru в оснащение сформированного КП."""

    async def lookup(*args: object, **kwargs: object) -> list[tuple]:
        """Возвращает публичный адрес для изолированной проверки."""
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]

    class Browser:
        """Возвращает страницу с опциями каталога без обращения к сети."""

        def __init__(self, *, pinned_ip: str) -> None:
            """Проверяет закреплённый адрес браузера."""
            assert pinned_ip == "8.8.8.8"

        async def load(self, url: str) -> AutoRuPage:
            """Возвращает HTML и список из панели комплектации."""
            assert url == URL
            return AutoRuPage(
                html=DETAIL_HTML,
                catalog_specs={},
                catalog_equipment=[
                    "Подогрев сидений",
                    "Климат-контроль",
                    "Камера заднего вида",
                    "Легкосплавные диски",
                ],
            )

    async def analyze(car, client, cache=None):
        """Сохраняет разобранные данные объявления."""
        return car, None

    async def photos(*args, **kwargs):
        """Исключает загрузку фотографий в проверке."""
        return [b"cover"]

    def render(
        candidate,
        price,
        images,
        *,
        fixed_price,
        branding,
        include_company_details: bool,
        contacts,
    ):
        """Проверяет опцию в данных, используемых шаблоном КП."""
        assert not include_company_details
        assert "Подогрев сидений (по каталогу)" in proposal_features(candidate.listing)
        return b"pdf"

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    monkeypatch.setattr("app.infra.listings.VisibleAutoRuLoader", Browser)
    monkeypatch.setattr("app.infra.listings.analyze_listing", analyze)
    monkeypatch.setattr("app.infra.listings.prepare_reviewed_photos", photos)
    monkeypatch.setattr("app.infra.listings.render_offer", render)
    monkeypatch.setattr("app.infra.listings.offer_client", lambda settings: None)
    monkeypatch.setattr("app.infra.listings.photo_client", lambda settings: None)
    result = await DirectListingProcessor().prepare(URL, "auto_ru")
    assert result.content == b"pdf"


@pytest.mark.asyncio
async def test_auto_ru_browser_rejects_private_dns(monkeypatch):
    async def lookup(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    with pytest.raises(QuoteError, match="Не удалось получить объявление"):
        await DirectListingProcessor().prepare(
            "https://auto.ru/cars/used/sale/bmw/x5/123456789-abcdef/", "auto_ru"
        )


@pytest.mark.asyncio
async def test_auto_ru_browser_reports_captcha(monkeypatch):
    async def lookup(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]

    class Browser:
        def __init__(self, *, pinned_ip):
            assert pinned_ip == "8.8.8.8"

        async def load(self, url):
            raise ProviderAccessRestricted("CAPTCHA")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    monkeypatch.setattr("app.infra.listings.VisibleAutoRuLoader", Browser)
    with pytest.raises(QuoteError, match="CAPTCHA") as error:
        await DirectListingProcessor().prepare(
            "https://auto.ru/cars/used/sale/bmw/x5/123456789-abcdef/", "auto_ru"
        )
    assert not error.value.temporary
