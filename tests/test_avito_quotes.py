"""Проверки от приёма ссылки Авито до выдачи PDF с контролируемой браузерной сессией."""

from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import httpx
import pytest
from app.accounts.models import SessionUser
from app.api.dependencies import current_user
from app.api.main import app
from app.core.config import Settings
from app.infra.files import LocalFiles
from app.infra.listings import DirectListingProcessor
from app.quotes.models import QuoteError
from app.quotes.ports import Files
from app.quotes.service import QuoteService
from app.quotes.user_ports import UserQuotes
from patchright.sync_api import Page
from PIL import Image
from pypdf import PdfReader
from scrapling.engines.toolbelt.custom import Response
from test_avito import CARD, PHOTO, URL, mock_browser_session
from test_quotes import MemoryQuotes


@pytest.mark.parametrize("manual", [False, True])
async def test_avito_quote_pdf(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    dishka_overrides: Callable[..., None],
    manual: bool,
) -> None:
    """Проверяет создание заявки, цену, историю и PDF без внешних запросов."""
    repo = MemoryQuotes()
    files = LocalFiles(str(tmp_path))
    dishka_overrides({UserQuotes: repo, Files: files})
    settings = Settings(avito_proxy_server="", avito_browser_profile_path=tmp_path / "profile")
    monkeypatch.setattr("app.infra.listings.get_settings", lambda: settings)
    monkeypatch.setenv("LEASING_MARKUP_MIN_RUB", "300000")
    monkeypatch.setenv("LEASING_MARKUP_RATE", "0.03")
    monkeypatch.setenv("LEASING_VAT_RATE", "0.22")
    monkeypatch.setattr("app.infra.listings.leasing_client", Mock())
    monkeypatch.setattr("app.infra.listings.photo_client", Mock())
    monkeypatch.setattr("app.infra.listings.analyze_listing", AsyncMock(side_effect=TimeoutError))
    image = BytesIO()
    Image.new("RGB", (800, 600), "gray").save(image, "JPEG")
    review = AsyncMock(return_value=[image.getvalue()])
    monkeypatch.setattr("app.infra.listings.prepare_reviewed_photos", review)
    html = (
        CARD.replace("</h1>", "<span>Новый</span></h1>")
        .replace("Цена с НДС.", "Цeна укaзанa c НДС 22%")
        .replace(
            "<p>Комплектация:</p><p>• Обогрев руля</p>",
            "<p>B кoмплeктации:<br>◽️ Пнeвмoпoдвecка;<br>◽️ Mузыка Hаrmаn-Kardon;"
            "<br>◽️ Обогрев руля;<br>◽️ Аррlе СаrРlаy/Аndrоid Аutо."
            "<br>Условия покупки<br>• Доставка по России</p>",
        )
        .replace(' alt="Новый Aston Martin DBX 4.0 AT, 2026, цена 43046600 руб., Москва"', "")
        .replace(
            "</body>",
            '<div id="item-view-address"><h2>Расположение</h2>'
            "<div><span>Москва, 1-я ул. Машиностроения, 10</span>"
            "<span>Дубровка</span></div></div></body>",
        )
    )
    if manual:
        html = html.replace("43046600", "").replace("43&nbsp;046&nbsp;600 ₽", "")
    mock_browser_session(monkeypatch, html)

    async def authenticated() -> SessionUser:
        """Возвращает владельца тестовой заявки."""
        return SessionUser(id=uuid4(), email="test@example.org", roles=[], permissions=[])

    monkeypatch.setitem(app.dependency_overrides, current_user, authenticated)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        assert "avito" in {item["id"] for item in (await client.get("/api/platforms")).json()}
        response = await client.post(
            "/api/quotes",
            json={"url": URL + "?context=x", "manual_price_rub": "42000000" if manual else None},
        )
        assert response.status_code == 202
        data = response.json()
        assert (data["url"], data["platform"], data["status"]) == (URL, "avito", "queued")
        quote = repo.item
        assert quote is not None
        await QuoteService(repo, DirectListingProcessor(), files).process(quote.id, 1)
        path = f"/api/quotes/{quote.id}"
        result = (await client.get(path)).json()
        assert result["status"] == "ready", result["error"]
        assert result["vehicle_make"] == "Aston Martin"
        assert result["vehicle_model"] == "DBX"
        assert result["vehicle_year"] == 2026
        assert review.await_args is not None and review.await_args.args[0] == [PHOTO]
        pdf = await client.get(path + "/pdf")
        assert pdf.status_code == 200
        pages = PdfReader(BytesIO(pdf.content)).pages
        assert len(pages) == 1
        cover = "".join(pages[0].extract_text().split())
        assert "DBX" in cover and ("42000000" if manual else "44337998") in cover
        assert "Россия" in cover and "МОСКВА" not in cover.upper()
        assert "МАШИНОСТРОЕНИЯ" not in cover.upper() and "ДУБРОВКА" not in cover.upper()
        assert "Пневмоподвеска" in cover and "Обогревруля" in cover
        assert "Harman-Kardon" in cover and "AppleCarPlay/AndroidAuto" in cover
        assert "Доставка" not in cover and "требуетуточнения" not in cover


@pytest.mark.parametrize(("status", "reason"), [(429, "HTTP 429"), (439, "CAPTCHA")])
async def test_no_retry_for_avito_restrictions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    status: int,
    reason: str,
) -> None:
    """Воркер не повторяет ограниченный площадкой запрос автоматически."""
    settings = Settings(avito_proxy_server="", avito_browser_profile_path=tmp_path)
    monkeypatch.setattr("app.infra.listings.get_settings", lambda: settings)
    mock_browser_session(monkeypatch, "<title>Доступ ограничен</title>", status)
    with pytest.raises(QuoteError, match=reason) as error:
        await DirectListingProcessor().prepare(URL, "avito")
    assert not error.value.temporary


async def test_avito_options_panel_supplies_pdf_equipment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Доводит опции из браузерной панели до PDF при пустом описании оснащения."""
    settings = Settings(avito_proxy_server="", avito_browser_profile_path=tmp_path)
    monkeypatch.setattr("app.infra.listings.get_settings", lambda: settings)
    monkeypatch.setattr("app.infra.listings.leasing_client", Mock())
    monkeypatch.setattr("app.infra.listings.photo_client", Mock())
    monkeypatch.setattr("app.infra.listings.analyze_listing", AsyncMock(side_effect=TimeoutError))
    image = BytesIO()
    Image.new("RGB", (800, 600), "gray").save(image, "JPEG")
    monkeypatch.setattr(
        "app.infra.listings.prepare_reviewed_photos", AsyncMock(return_value=[image.getvalue()])
    )
    html = CARD.replace("<p>Комплектация:</p><p>• Обогрев руля</p>", "")
    session = mock_browser_session(monkeypatch, html).return_value
    response = session.fetch.return_value
    page = MagicMock(spec=Page)
    page.url = URL
    page.locator.return_value.first.locator.return_value.count.return_value = 0
    page.evaluate.return_value = ["Климат-контроль многозонный", "Кожаный руль"]
    page.wait_for_function.return_value.json_value.return_value = [
        "Кожаный руль",
        "Камера кругового обзора",
        "Подогрев сидений",
    ]

    def fetch(url: str, *, page_action: Callable[[Page], None]) -> Response:
        """Выполняет действие загрузчика в контролируемой вкладке."""
        assert url == URL
        page_action(page)
        return response

    session.fetch.side_effect = fetch
    quote = await DirectListingProcessor().prepare(URL, "avito")
    page.get_by_text.assert_called_once_with("Все опции", exact=True)
    page.get_by_text.return_value.first.click.assert_called_once()
    cover = "".join(PdfReader(BytesIO(quote.content)).pages[0].extract_text().split())
    assert "Климат-контрольмногозонный" in cover
    assert cover.count("Кожаныйруль") == 1
    assert "Камеракруговогообзора" in cover
    assert "Подогревсидений" in cover
    assert "требуетуточнения" not in cover
