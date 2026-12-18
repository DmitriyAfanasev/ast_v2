"""Providers available to the standalone leasing worker."""

from contextlib import AbstractAsyncContextManager, nullcontext

from app.providers.auto_ru import AutoRuProvider
from app.providers.avito import AvitoProvider
from app.providers.avito_search import AvitoSearchProvider
from app.providers.base import Provider, ProviderUnavailable
from app.providers.codex_search import CodexSearchProvider
from app.providers.drom import DromProvider


def get_provider(name: str, *, avito: AvitoProvider | None = None) -> Provider:
    """Возвращает провайдера по каноническому имени площадки."""
    name = {"auto.ru": "auto_ru", "autoru": "auto_ru"}.get(name, name)
    if name == "avito":
        return AvitoSearchProvider(avito)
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
    """Объединяет загрузки одного источника на время обработки его выдачи."""
    return provider.batch() if isinstance(provider, AutoRuProvider) else nullcontext()
