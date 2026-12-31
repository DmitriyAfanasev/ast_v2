"""Межпроцессные блокировки для локального тома кэша и КП."""

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


@contextmanager
def exclusive_file(path: Path) -> Iterator[None]:
    """Блокирует общий файл до закрытия дескриптора, включая выход по ошибке.

    :param path: Путь к ресурсу.
    :yields: Управление до выхода из контекста.
    """
    with path.open("a+b") as lock:
        if sys.platform == "win32":
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextmanager
def exclusive_directory(root: Path) -> Iterator[None]:
    """На POSIX сохраняет совместимость с блокировкой каталога старых воркеров.

    :param root: Корневой каталог.
    :yields: Управление до выхода из контекста.
    """
    if sys.platform == "win32":
        with exclusive_file(root / ".cache.lock"):
            yield
        return
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)
