import asyncio
import os
import threading
from pathlib import Path

import pytest
from app.core.config import Settings
from app.domain.errors import ListingExcluded
from app.domain.schemas import CarListing
from app.parsers.avito import parse_avito_listing
from app.providers.avito import (
    AvitoProvider,
)
from app.providers.base import (
    ProviderUnavailable,
)
from app.providers.browser_profile import lock_browser_profile
from app.services.offer_location import confirm_offer_location
from patchright.sync_api import Page, Route
from scrapling import Selector
from scrapling.engines.toolbelt.custom import Response
from support.avito import CARD, PHOTO, URL, mock_browser_session


@pytest.mark.skipif(not os.getenv("TEST_PROFILE_CHROMIUM"), reason="Нужен тестовый Chromium")
async def test_scrapling_persistent_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Проверяет галерею, опции и сохранение cookie между запусками Chrome."""
    monkeypatch.setenv("SCRAPLING_EXECUTABLE_PATH", os.environ["TEST_PROFILE_CHROMIUM"])
    cookies: list[set[str]] = []
    gallery = f"""
        <ul role="listbox"></ul>
        <div id="gallery-slider"><img src="{PHOTO}0"></div>
        <meta property="og:image" content="{PHOTO}-poster">
        <script>
        document.cookie = 'session_test=warm; Path=/; Secure';
        const list = document.querySelector('[role="listbox"]');
        for (let i = 0; i < 9; i++) {{
            const option = document.createElement('li');
            option.setAttribute('role', 'option');
            option.setAttribute('aria-selected', String(i === 0));
            if (i === 1) option.setAttribute('aria-label', 'Смотреть видео');
            option.innerHTML = '<button><img src="{PHOTO}-thumb' + i + '"></button>';
            option.querySelector('button').onclick = () => {{
                list.querySelector('[aria-selected=true]').setAttribute('aria-selected', 'false');
                option.setAttribute('aria-selected', 'true');
                const image = document.querySelector('#gallery-slider img');
                image.src = '{PHOTO}' + (i === 1 ? '-poster' : i - 1);
            }};
            list.append(option);
        }}
        </script>
    """
    html = CARD.replace(
        '<div data-marker="item-view/main-gallery">',
        '<div data-marker="item-view/main-gallery">' + gallery,
    ).replace(
        "</body>",
        """
        <section>
          <h2>Дополнительные опции</h2>
          <ul><li data-marker="item-view/item-advanced-params-group">
            <div data-marker="item-view/item-advanced-params-group-title">Салон</div>
            <ul data-marker="item-view/item-advanced-params-group-list"><li>Кожаный руль</li></ul>
          </li></ul>
          <button onclick="setTimeout(() => document.querySelector('dialog').showModal(), 150)">
            Все опции
          </button>
        </section>
        <section><h2>Стоимость владения</h2><p>ОСАГО</p></section>
        <dialog>
          <h2>Дополнительные опции</h2>
          <ul>
            <li data-marker="item-view/item-advanced-params-group">
              <div data-marker="item-view/item-advanced-params-group-title">Салон</div>
              <ul data-marker="item-view/item-advanced-params-group-list"><li>Кожаный руль</li></ul>
            </li>
            <li data-marker="item-view/item-advanced-params-group">
              <div data-marker="item-view/item-advanced-params-group-title">Обогрев</div>
              <ul data-marker="item-view/item-advanced-params-group-list">
                <li>Передних сидений</li>
              </ul>
            </li>
            <li data-marker="item-view/item-advanced-params-group">
              <div data-marker="item-view/item-advanced-params-group-title">Электропривод</div>
              <ul data-marker="item-view/item-advanced-params-group-list">
                <li>Передних сидений</li><li>Зеркал</li>
              </ul>
            </li>
          </ul>
          <button>Закрыть</button>
        </dialog>
        </body>
        """,
    )

    def serve(route: Route, url: str) -> None:
        """Отвечает только на запрос объявления, без сетевого обращения к Авито."""
        if route.request.url != url:
            route.abort()
            return
        cookies.append(set((route.request.header_value("cookie") or "").split("; ")) - {""})
        route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            headers={"Set-Cookie": "profile_test=saved; Max-Age=600; Path=/; Secure"},
            body=html,
        )

    monkeypatch.setattr("app.providers.avito.route_listing_request", serve)
    settings = Settings(
        avito_proxy_server="",
        avito_browser_profile_path=tmp_path,
        browser_headless=True,
        avito_session_idle_seconds=300,
    )
    for request_count in (2, 1):
        provider = AvitoProvider(settings)
        try:
            for _ in range(request_count):
                car = await provider.get_listing_by_url(URL)
                assert car.model == "DBX"
                assert car.photos == [f"{PHOTO}{i}" for i in range(8)]
                assert car.equipment == [
                    "Обогрев руля",
                    "Кожаный руль",
                    "Обогрев передних сидений",
                    "Электропривод передних сидений",
                    "Электропривод зеркал",
                ]
        finally:
            await provider.aclose()
    assert cookies == [
        set(),
        {"profile_test=saved", "session_test=warm"},
        {"profile_test=saved"},
    ]


async def test_visible_browser_keeps_session_during_verification(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Сохраняет сессионные cookies, если для проверки уже открыт видимый браузер."""
    factory = mock_browser_session(monkeypatch, CARD)
    session = factory.return_value
    session.fetch.side_effect = [
        Response(URL, "<title>Доступ ограничен</title>", 429, "", {}, {}, {}),
        Response(URL, CARD, 200, "", {}, {}, {}),
    ]
    provider = AvitoProvider(
        Settings(
            browser_headless=False,
            avito_browser_profile_path=tmp_path,
            avito_session_idle_seconds=300,
        ),
    )
    try:
        assert (await provider.get_listing_by_url(URL)).model == "DBX"
        factory.assert_called_once()
        session.close.assert_not_called()
    finally:
        await provider.aclose()
    session.close.assert_called_once()


async def test_warm_profile_locked_until_idle_close(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Освобождает профиль по лимиту страниц и после простоя следующей сессии."""
    factory = mock_browser_session(monkeypatch, CARD)
    provider = AvitoProvider(
        Settings(
            avito_browser_profile_path=tmp_path,
            avito_session_idle_seconds=1,
            browser_session_max_pages=2,
        ),
    )
    try:
        await provider.get_listing_by_url(URL)
        with pytest.raises(ProviderUnavailable, match="занят"):
            async with lock_browser_profile(str(tmp_path), timeout_seconds=0):
                pytest.fail("Браузер ещё открыт")
        await provider.get_listing_by_url(URL)
        async with lock_browser_profile(str(tmp_path), timeout_seconds=0):
            factory.return_value.close.assert_called_once()
        assert (await provider.get_listing_by_url(URL)).source_url == URL
        async with lock_browser_profile(str(tmp_path), timeout_seconds=3):
            assert factory.return_value.close.call_count == 2
    finally:
        await provider.aclose()


async def test_browser_failure_releases_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """После сбоя загрузки другой процесс сразу может занять профиль."""
    factory = mock_browser_session(monkeypatch, CARD)
    factory.return_value.fetch.side_effect = OSError("сбой браузера")
    provider = AvitoProvider(Settings(avito_browser_profile_path=tmp_path))
    try:
        with pytest.raises(ProviderUnavailable):
            await provider.get_listing_by_url(URL)
        async with lock_browser_profile(str(tmp_path), timeout_seconds=0):
            factory.return_value.close.assert_called_once()
    finally:
        await provider.aclose()


async def test_mail_card_deadline_preserves_busy_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Поиск отклоняет медленную карточку до завершения потока и не переиспользует её ответ."""
    factory = mock_browser_session(monkeypatch, CARD)
    original = parse_avito_listing(Selector(CARD), page_url=URL)
    candidate = original.model_copy(update={"source": "avtonika"})
    started = asyncio.Event()
    finish = threading.Event()
    loop = asyncio.get_running_loop()

    def blocked_read(url: str) -> CarListing:
        """Имитирует синхронный браузер, который не прерывается по отмене корутины."""
        loop.call_soon_threadsafe(started.set)
        assert finish.wait(timeout=5)
        return original

    provider = AvitoProvider(
        Settings(avito_browser_profile_path=tmp_path, avito_session_idle_seconds=0),
        listing_timeout=0.2,
    )
    try:
        with monkeypatch.context() as patch:
            patch.setattr(provider.browser, "fetch_listing", blocked_read)
            async with asyncio.timeout(2):
                with pytest.raises(ListingExcluded, match="подтвердить адрес"):
                    await confirm_offer_location(candidate, None, provider.get_listing_by_url)
                assert started.is_set()
                with pytest.raises(ProviderUnavailable, match="срок чтения"):
                    await provider.get_listing_by_url(URL)
                with pytest.raises(ProviderUnavailable, match="занят"):
                    async with lock_browser_profile(str(tmp_path), timeout_seconds=0):
                        pytest.fail("Профиль занят медленной загрузкой")
        finish.set()
        async with lock_browser_profile(str(tmp_path), timeout_seconds=2):
            pass
        assert (await provider.get_listing_by_url(URL)).source_url == URL
        factory.return_value.close.assert_called_once()
    finally:
        finish.set()
        await provider.aclose()


async def test_cancelled_request_holds_profile_until_browser_stops(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Отмена ручной проверки не отдаёт второму процессу ещё открытый профиль."""
    factory = mock_browser_session(monkeypatch, CARD)
    tab = factory.return_value.context.new_page.return_value
    tab.url = URL
    tab.content.return_value = CARD
    provider = AvitoProvider(Settings(avito_browser_profile_path=tmp_path))
    started = asyncio.Event()
    finish = threading.Event()
    loop = asyncio.get_running_loop()

    def wait_for_user(page: Page) -> None:
        """Удерживает вкладку до разрешения завершить ручную проверку."""
        loop.call_soon_threadsafe(started.set)
        assert finish.wait(timeout=5)

    request = asyncio.create_task(provider.get_listing_by_url(URL, manual_check=wait_for_user))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        request.cancel()
        await asyncio.sleep(0)
        with pytest.raises(ProviderUnavailable, match="занят"):
            async with lock_browser_profile(str(tmp_path), timeout_seconds=0):
                pytest.fail("Ручная проверка не завершена")
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await request
        async with lock_browser_profile(str(tmp_path), timeout_seconds=0):
            factory.return_value.close.assert_called_once()
    finally:
        finish.set()
        await provider.aclose()
