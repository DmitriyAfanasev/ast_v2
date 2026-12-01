"""Providers available to the standalone leasing worker."""

from app.providers.auto_ru import AutoRuProvider
from app.providers.avito import AvitoProvider
from app.providers.base import Provider, ProviderUnavailable
from app.providers.drom import DromProvider


def get_provider(name: str) -> Provider:
    name = {"auto.ru": "auto_ru", "autoru": "auto_ru"}.get(name, name)
    providers = {"auto_ru": AutoRuProvider, "avito": AvitoProvider, "drom": DromProvider}
    try:
        return providers[name]()
    except KeyError as exc:
        raise ProviderUnavailable(f"unknown provider: {name}") from exc
