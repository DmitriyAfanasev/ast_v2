import asyncio
import logging
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.parsers.auto_ru import parse_auto_ru_html
from app.providers.auto_ru import AutoRuProvider
from app.providers.base import ProviderUnavailable
from app.providers.playwright_pages import (
    allowed_pinned_request,
    is_access_challenge,
    matches_catalog_request,
    open_catalog_specs,
    open_equipment_options,
    parse_catalog_specs,
    resolve_static_host,
)
from playwright.async_api import TimeoutError as PlaywrightTimeoutError


@pytest.mark.parametrize(
    ("url", "method", "resource_type", "allowed"),
    [
        ("https://auto.ru/cars/", "GET", "document", True),
        ("https://st.avto.ru/app.js", "GET", "script", True),
        ("https://st.avto.ru/app.css", "GET", "stylesheet", True),
        ("https://st.avto.ru/app.js", "POST", "script", False),
        ("https://st.avto.ru/data", "GET", "fetch", False),
        ("https://st.avto.ru@evil.example/app.js", "GET", "script", False),
        ("http://st.avto.ru/app.js", "GET", "script", False),
        ("https://st.avto.ru:444/app.js", "GET", "script", False),
    ],
)
def test_pinned_browser_allows_only_required_static_resources(
    url: str,
    method: str,
    resource_type: str,
    allowed: bool,
) -> None:
    """Разрешает скрипты панели и сохраняет ограничения остальных запросов."""
    assert allowed_pinned_request(url, method, resource_type) is allowed


@pytest.mark.asyncio
@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.1", "169.254.169.254"])
async def test_static_host_rejects_nonpublic_addresses(
    monkeypatch: pytest.MonkeyPatch,
    address: str,
) -> None:
    """Не разрешает частные адреса сервера статических ресурсов."""

    async def lookup(*args: object, **kwargs: object) -> list[tuple]:
        """Подменяет DNS закрытым адресом."""
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    with pytest.raises(ProviderUnavailable):
        await resolve_static_host()


@pytest.mark.parametrize(
    ("title", "url", "expected"),
    [
        ("Верификация", "https://auto.ru/rossiya/cars/zeekr/all/", True),
        ("Вы не робот?", "https://auto.ru/", True),
        ("", "https://auto.ru/tmgrdfrend/showcaptcha", True),
        ("Купить Zeekr", "https://auto.ru/rossiya/cars/zeekr/all/", False),
    ],
)
def test_auto_ru_access_challenge_detection(title: str, url: str, expected: bool) -> None:
    """Отличает страницу проверки доступа от обычной выдачи объявлений."""
    assert is_access_challenge(title, url) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("present", "needs_click"), [(True, False), (True, True), (False, False)])
async def test_all_options_control_extracts_trim_catalog(present: bool, needs_click: bool) -> None:
    """Проверяет чтение опций, закрытие клавишей Esc и резервный клик по кнопке."""
    control = SimpleNamespace(
        wait_for=AsyncMock(side_effect=None if present else PlaywrightTimeoutError("timeout")),
        click=AsyncMock(),
    )
    options = SimpleNamespace(
        first=SimpleNamespace(wait_for=AsyncMock()),
        all_text_contents=AsyncMock(return_value=["Подогрев сидений", "Климат-контроль"]),
    )
    closer = SimpleNamespace(click=AsyncMock())
    wait_hidden = AsyncMock(side_effect=PlaywrightTimeoutError("timeout") if needs_click else None)
    panel = SimpleNamespace(
        locator=lambda selector: options,
        get_by_test_id=lambda key: closer,
        first=SimpleNamespace(wait_for=wait_hidden),
    )
    page = SimpleNamespace(
        url="https://auto.ru/test",
        keyboard=SimpleNamespace(press=AsyncMock()),
        locator=lambda selector: panel,
        get_by_role=lambda *args, **kwargs: SimpleNamespace(
            # Кнопки ещё нет при открытии страницы, она может появиться позже.
            count=AsyncMock(return_value=0), first=control,
        ),
    )
    result = await open_equipment_options(page)
    assert result == (["Подогрев сидений", "Климат-контроль"] if present else [])
    assert control.click.await_count == int(present)
    assert closer.click.await_count == int(needs_click)
    if present:
        page.keyboard.press.assert_awaited_once_with("Escape")
        wait_hidden.assert_awaited_once_with(state="hidden", timeout=1000)
    else:
        page.keyboard.press.assert_not_awaited()


def make_page():
    button = SimpleNamespace(wait_for=AsyncMock(), click=AsyncMock())
    button_locator = SimpleNamespace(first=button)
    closer = SimpleNamespace(count=AsyncMock(return_value=0))
    option = SimpleNamespace(wait_for=AsyncMock())
    options = SimpleNamespace(first=option, count=AsyncMock(return_value=47))
    page = SimpleNamespace(
        url="https://auto.ru/cars/new/group/lexus/rx/1/2/12345678-abcdef12/",
        get_by_role=lambda *args, **kwargs: button_locator,
        get_by_test_id=lambda *args: closer,
        locator=lambda *args: options,
    )
    return page, button, option


@pytest.mark.asyncio
async def test_catalog_panel_logs_success(caplog):
    page, button, option = make_page()
    with caplog.at_level(logging.INFO):
        await open_catalog_specs(page)
    button.click.assert_awaited_once()
    option.wait_for.assert_awaited_once()
    assert "характеристики открыты" in caplog.text and "count=47" in caplog.text
    assert page.url in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "where,stage",
    [
        ("button", "ожидание кнопки"),
        ("click", "нажатие кнопки"),
        ("options", "загрузка характеристик"),
    ],
)
async def test_catalog_panel_logs_failing_step(caplog, where, stage):
    page, button, option = make_page()
    task = {"button": button.wait_for, "click": button.click, "options": option.wait_for}[where]
    task.side_effect = PlaywrightTimeoutError("timeout")
    with caplog.at_level(logging.INFO):
        await open_catalog_specs(page)
    assert f"этап={stage}" in caplog.text and "TimeoutError" in caplog.text
    assert page.url in caplog.text


def test_catalog_panel_specs_are_parsed_from_detail():
    url = "https://auto.ru/cars/new/group/lexus/rx/24079465/24079474/1160982230-6443dfcb/"
    html = """<h1 class="CardHead__title">Lexus RX, 2025</h1>
      <div class="PriceUsedOfferNew-x">6 500 000 ₽</div>
      <div role="dialog" aria-modal="true"><ul>
      <li class="ModificationInfo__option-hNkzE"><span class="ModificationInfo__optionName-TpyDe">Колёсная база</span>
      <span class="ModificationInfo__optionValue-KNxX3">2850 мм</span></li></ul></div>"""
    (listing,) = parse_auto_ru_html(html, page_url=url)
    assert listing.extra["catalog_specs"]["Колёсная база"] == "2850 мм"


def test_catalog_response_is_recorded_as_catalog_specs_for_exact_listing():
    url = "https://auto.ru/cars/new/group/lexus/rx/24079465/24079474/1160982230-6443dfcb/"
    payload = {
        "data": {
            "tech_info_group": [
                {
                    "entity": [
                        {"id": "power", "name": "Мощность", "value": "248", "units": "л.с."},
                        {
                            "id": "wheel_base",
                            "name": "Колёсная база",
                            "value": "2850",
                            "units": "мм",
                        },
                        {"id": "bad", "name": "Пробег", "value": None},
                    ]
                }
            ]
        }
    }
    specs = parse_catalog_specs(payload)
    assert specs == {"Мощность": "248 л.с.", "Колёсная база": "2850 мм"}
    html = """<h1 class="CardHead__title">Lexus RX, 2025</h1>
      <div class="PriceUsedOfferNew-x">6 500 000 ₽</div>"""
    (listing,) = AutoRuProvider()._parse_listings(html, page_url=url, catalog_specs=specs)
    assert listing.extra["catalog_specs"] == specs
    assert listing.mileage_km is None


def test_malformed_catalog_response_is_ignored():
    assert parse_catalog_specs({"data": {"tech_info_group": "invalid"}}) == {}
    assert (
        parse_catalog_specs(
            {
                "data": {
                    "tech_info_group": [
                        {
                            "entity": [
                                {"name": "A", "value": {"nested": "invalid"}},
                            ]
                        }
                    ]
                }
            }
        )
        == {}
    )


def test_catalog_response_must_match_expected_modification():
    url = "https://auto.ru/-/ajax/desktop-search/getCatalogTechInfo/"
    assert matches_catalog_request(url, "POST", 200, '{"tech_param_id":"23762631"}', "23762631")
    assert not matches_catalog_request(url, "POST", 200, '{"tech_param_id":"42"}', "23762631")
    assert not matches_catalog_request(url, "POST", 200, "invalid", "23762631")
    assert not matches_catalog_request(
        url.replace("auto.ru", "example.com"), "POST", 200, "{}", "23762631"
    )
    assert not matches_catalog_request(url, "GET", 200, '{"tech_param_id":"23762631"}', "23762631")
