"""Providers available to the standalone leasing worker."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from decimal import Decimal

from app.domain.schemas import CarListing
from app.providers.apify_avito import ApifyAvito, ApifyCache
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
    apify: ApifyAvito | None = None,
    ready: bool = False,
) -> Provider:
    """Возвращает провайдера по каноническому имени площадки."""
    name = PROVIDER_ALIASES.get(name, name)
    if name == "avito":
        return AvitoSearchProvider(avito, apify=None if ready else apify)
    if name == "drom" and ready:
        return DromProvider(require_active=True, preload_details=False)
    providers: dict[str, type[Provider]] = {
        "auto_ru": AutoRuProvider,
        "drom": DromProvider,
        "codex": CodexSearchProvider,
        "avtonika": AvtonikaProvider,
    }
    try:
        return providers[name]()
    except KeyError as exc:
        raise ProviderUnavailable(f"unknown provider: {name}") from exc


def detail_batch(provider: Provider) -> AbstractAsyncContextManager[None]:
    """Объединяет загрузки одного источника на время обработки его выдачи."""
    return provider.batch() if isinstance(provider, AutoRuProvider) else nullcontext()


def request_providers(factory: Callable[[str], Provider]) -> Callable[[str], Provider]:
    """Делит кэш выдачи и лимит платных поисков между попытками одного письма."""
    pages: dict[str, str] = {}
    apify_cache: ApifyCache = {}
    details: dict[str, tuple[Decimal, CarListing]] = {}

    def create(name: str) -> Provider:
        """Сохраняет независимые индексы карточек каждого этапа."""
        provider = factory(name)
        if isinstance(provider, AvitoSearchProvider):
            provider.apify_cache = apify_cache
        if isinstance(provider, (AutoRuProvider, DromProvider)):
            provider.search_pages = pages
        if isinstance(provider, DromProvider):
            provider.search_details = details
        return provider

    return create
