"""Providers available to the standalone leasing worker."""

from app.providers.auto_ru import AutoRuProvider
from app.providers.base import Provider, ProviderUnavailable
from app.providers.codex_search import CodexSearchProvider
from app.providers.drom import DromProvider


def get_provider(name: str) -> Provider:
    """Возвращает провайдера по каноническому имени площадки."""
    name = {"auto.ru": "auto_ru", "autoru": "auto_ru"}.get(name, name)
    providers: dict[str, type[Provider]] = {
        "auto_ru": AutoRuProvider,
        "drom": DromProvider,
        "codex": CodexSearchProvider,
    }
    try:
        return providers[name]()
    except KeyError as exc:
        raise ProviderUnavailable(f"unknown provider: {name}") from exc
