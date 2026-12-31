"""Площадки для поиска автомобилей по заявке."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from decimal import Decimal

import httpx

from app.domain.schemas import CarListing
from app.providers.auto_ru import AutoRuProvider
from app.providers.avito import AvitoProvider
from app.providers.avito_search import AvitoSearchProvider
from app.providers.avtonika import AvtonikaProvider
from app.providers.base import Provider, ProviderUnavailable
from app.providers.codex_search import CodexSearchProvider
from app.providers.drom import DromProvider

PROVIDER_ALIASES = {"auto.ru": "auto_ru", "autoru": "auto_ru"}


def get_provider(
    name: str,
    *,
    avito: AvitoProvider | None = None,
    avtonika_http: httpx.AsyncClient | None = None,
) -> Provider:
    """Возвращает провайдера по каноническому имени площадки.

    :param name: Имя для поиска или отображения.
    :param avito: Клиент площадки Авито.
    :param avtonika_http: Общий клиент Автоники или None для отдельного подключения.
    :returns: Источник объявлений для указанной площадки.
    :raises ProviderUnavailable: Площадка не вернула пригодный ответ.
    """
    name = PROVIDER_ALIASES.get(name, name)
    if name == "avito":
        return AvitoSearchProvider(avito)
    if name == "avtonika":
        return AvtonikaProvider(
            avito.get_listing_by_url if avito else None,
            client=avtonika_http,
        )
    providers: dict[str, type[Provider]] = {
        "auto_ru": AutoRuProvider,
        "drom": DromProvider,
        "codex": CodexSearchProvider,
    }
    try:
        return providers[name]()
    except KeyError as exc:
        raise ProviderUnavailable(f"unknown provider: {name}") from exc


def detail_batch(provider: Provider) -> AbstractAsyncContextManager[None]:
    """Объединяет загрузки одного источника на время обработки его выдачи.

    :param provider: Клиент площадки объявлений.
    :returns: Контекст совместной загрузки карточек.
    """
    return provider.batch() if isinstance(provider, AutoRuProvider) else nullcontext()


def request_providers(factory: Callable[[str], Provider]) -> Callable[[str], Provider]:
    """Делит успешные страницы выдачи только между попытками одного письма.

    :param factory: Фабрика зависимостей.
    :returns: Фабрика источников на время запроса.
    """
    pages: dict[str, str] = {}
    details: dict[str, tuple[Decimal, CarListing]] = {}

    def create(name: str) -> Provider:
        """Сохраняет независимые индексы карточек каждого этапа.

        :param name: Имя для поиска или отображения.
        :returns: Источник объявлений для указанной площадки.
        """
        provider = factory(name)
        if isinstance(provider, (AutoRuProvider, DromProvider)):
            provider.search_pages = pages
        if isinstance(provider, DromProvider):
            provider.search_details = details
        return provider

    return create
