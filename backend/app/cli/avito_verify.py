"""Открывает одно объявление в видимом Chromium с профилем воркера Авито."""

import argparse
import asyncio

from dishka import make_async_container
from patchright.sync_api import Page
from patchright.sync_api import TimeoutError as BrowserTimeout

from app.core.config import Settings
from app.domain.errors import InvalidListing
from app.infra.container import ApplicationProvider
from app.providers.avito import AvitoProvider
from app.providers.base import ProviderUnavailable
from app.quotes.links import resolve_link


def wait_for_listing(
    page: Page,
) -> None:
    """Ожидает до трёх минут, пока пользователь сам пройдёт проверку на странице."""
    print(
        "Если Авито запросило проверку, пройдите её в открытом окне. Ожидаю до 3 минут.",
        flush=True,
    )
    try:
        page.locator('[data-marker="item-view/title-info"]').first.wait_for(
            state="visible",
            timeout=180_000,
        )
    except BrowserTimeout as exc:
        raise InvalidListing("Карточка не появилась за 3 минуты") from exc


async def verify(
    url: str,
) -> int:
    """Открывает проверенную ссылку и подтверждает доступ только после разбора карточки."""
    try:
        platform, canonical = resolve_link(url)
        if platform != "avito":
            raise InvalidListing("Нужна прямая ссылка на автомобиль Авито")
        async with make_async_container(ApplicationProvider()) as container:
            settings = await container.get(Settings)
            provider = AvitoProvider(settings)
            try:
                car = await provider.get_listing_by_url(canonical, manual_check=wait_for_listing)
            finally:
                await provider.aclose()
    except (InvalidListing, ProviderUnavailable, OSError) as exc:
        print(f"Доступ к карточке не подтверждён ({type(exc).__name__}).")
        return 1
    print(f"Карточка открыта. {car.brand} {car.model}, фото при открытии — {len(car.photos)}.")
    print("Браузер закрылся, профиль сохранён. Можно повторить заявку в истории.")
    return 0


def main() -> int:
    """Запускает разовую проверку профиля без создания заявки или расхода квоты."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="Прямая HTTPS-ссылка на автомобиль Авито")
    return asyncio.run(verify(parser.parse_args().url))


if __name__ == "__main__":
    raise SystemExit(main())
