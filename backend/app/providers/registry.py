"""Providers available to the standalone leasing worker."""

from app.providers.auto_ru import AutoRuProvider
from app.providers.avito import AvitoProvider
from app.providers.avito_search import AvitoSearchProvider
from app.providers.base import Provider, ProviderUnavailable
from app.providers.codex_search import CodexSearchProvider
from app.providers.drom import DromProvider


def get_provider(
    name: str,
    *,
    avito: AvitoProvider | None = None,
    ready: bool = False,
) -> Provider:
    """Возвращает провайдера по каноническому имени площадки."""
    name = {"auto.ru": "auto_ru", "autoru": "auto_ru"}.get(name, name)
    if name == "avito":
        return AvitoSearchProvider(avito)
    if name == "drom" and ready:
        return DromProvider(require_active=True, preload_details=False)
    providers: dict[str, type[Provider]] = {
        "auto_ru": AutoRuProvider,
        "drom": DromProvider,
        "codex": CodexSearchProvider,
    }
    try:
        return providers[name]()
    except KeyError as exc:
        raise ProviderUnavailable(f"unknown provider: {name}") from exc
