"""Параметры запуска браузеров для загрузки страниц площадок."""

import os
from pathlib import Path


def disk_cache_flag(size_mib: int) -> str:
    """Переводит размер дискового HTTP-кеша из МиБ в байты для Chromium.

    :param size_mib: Размер в МиБ.
    :returns: Аргумент запуска браузера для кэша.
    """
    return f"--disk-cache-size={size_mib * 1024**2}"


def marketplace_browser_args(cache_mib: int) -> list[str]:
    """Задаёт параметры Chromium для Playwright, включая ограничение UDP в WebRTC.

    :param cache_mib: Объём кэша в МиБ.
    :returns: Аргументы запуска браузера.
    """
    return [
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--force-webrtc-ip-handling-policy",
        disk_cache_flag(cache_mib),
    ]


def chrome_environment() -> dict[str, str]:
    """Возвращает окружение без схем GTK, поставляемых Snap-редактором.

    Системный Chrome не должен загружать такие схемы, поэтому связанные пути
    ``GSETTINGS_SCHEMA_DIR``, ``GTK_PATH`` и элементы ``XDG_DATA_DIRS``
    отфильтровываются.

    :returns: Переменные окружения браузера.
    """
    env = dict(os.environ)
    for key in ("GSETTINGS_SCHEMA_DIR", "GTK_PATH"):
        if "snap" in Path(env.get(key, "")).parts:
            env.pop(key, None)
    if "XDG_DATA_DIRS" in env:
        env["XDG_DATA_DIRS"] = ":".join(
            directory
            for directory in env["XDG_DATA_DIRS"].split(":")
            if directory and "snap" not in Path(directory).parts
        )
    return env
