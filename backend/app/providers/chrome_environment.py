"""Окружение рабочего стола для локальных проверок Chrome."""

import os
from pathlib import Path


def chrome_environment() -> dict[str, str]:
    """Возвращает окружение без схем GTK, поставляемых Snap-редактором.

    Системный Chrome не должен загружать такие схемы, поэтому связанные пути
    ``GSETTINGS_SCHEMA_DIR``, ``GTK_PATH`` и элементы ``XDG_DATA_DIRS``
    отфильтровываются.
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
