"""Открывает одну выдачу Авито через прокси из .env в видимом Chrome."""

import logging
from pathlib import Path
from tempfile import TemporaryDirectory

from app.core.config import Settings
from app.domain.schemas import CarSearchFilters
from app.parsers.avito import build_search_url
from app.providers.avito import AvitoBrowser
from patchright.sync_api import Error as BrowserError
from pydantic import ValidationError


def main() -> int:
    """Показывает страницу до Enter и удаляет временный профиль после закрытия."""
    logging.disable(logging.CRITICAL)
    with TemporaryDirectory(prefix="ast-avito-") as profile:
        try:
            settings = Settings(browser_headless=False, avito_browser_profile_path=Path(profile))
        except ValidationError:
            print("Проверьте параметры в .env.")
            return 1
        if not (
            settings.avito_proxy_server.strip()
            and settings.avito_proxy_username
            and settings.avito_proxy_password.get_secret_value()
        ):
            print("Заполните AVITO_PROXY_SERVER, AVITO_PROXY_USERNAME и AVITO_PROXY_PASSWORD.")
            return 1
        browser = AvitoBrowser(settings)
        url = build_search_url(CarSearchFilters(brand="BMW", model="X3"))
        try:
            session, context = browser.open_session(headless=False)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.bring_to_front()
                print(f"Открываю {url}", flush=True)
                try:
                    response = page.goto(url, wait_until="domcontentloaded", timeout=45_000)
                    print("HTTP", response.status if response else "нет ответа")
                except BrowserError as error:
                    print("Ошибка загрузки", type(error).__name__)
                input("Нажмите Enter в терминале, чтобы закрыть браузер… ")
            finally:
                session.close()
        except (BrowserError, RuntimeError, OSError) as error:
            print("Ошибка браузера", type(error).__name__)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
