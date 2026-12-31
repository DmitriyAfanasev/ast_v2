"""Открывает одно объявление в видимом Chromium с профилем воркера Авито."""

import argparse
import asyncio

from dishka import make_async_container
from patchright.sync_api import Page

from app.core.config import Settings
from app.core.logging import configure_logging
from app.domain.errors import InvalidListing
from app.infra.container import ApplicationProvider
from app.providers.avito import AvitoProvider
from app.providers.avito_check.results import ManualCheckTimeout, wait_for_manual_check
from app.providers.base import ProviderUnavailable
from app.quotes.links import resolve_link


def wait_for_listing(page: Page) -> None:
    """Ожидает до трёх минут, пока пользователь сам пройдёт проверку на странице.

    :param page: Страница для обработки.
    """
    print(
        "Если Авито запросило проверку, пройдите её в открытом окне. Ожидаю до 3 минут.",
        flush=True,
    )
    wait_for_manual_check(page, timeout_seconds=180)


async def verify(url: str) -> int:
    """Открывает проверенную ссылку и подтверждает доступ только после разбора карточки.

    :param url: Адрес ресурса.
    :returns: Код завершения проверки.
    :raises InvalidListing: Нужна прямая ссылка на автомобиль Авито.
    """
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
    except ManualCheckTimeout:
        print("Карточка не появилась за 3 минуты. Время ручной проверки истекло.")
        return 1
    except (InvalidListing, ProviderUnavailable, OSError) as exc:
        print(f"Доступ к карточке не подтверждён ({type(exc).__name__}).")
        return 1
    print(f"Карточка открыта. {car.brand} {car.model}, фото при открытии — {len(car.photos)}.")
    print("Браузер закрылся, профиль сохранён. Можно повторить заявку в истории.")
    return 0


def main() -> int:
    """Запускает разовую проверку профиля без создания заявки или расхода квоты.

    :returns: Код завершения процесса.
    """
    configure_logging("avito_verify")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="Прямая HTTPS-ссылка на автомобиль Авито")
    return asyncio.run(verify(parser.parse_args().url))


if __name__ == "__main__":
    raise SystemExit(main())
