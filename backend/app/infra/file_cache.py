"""Необязательный постоянный кэш результатов на подключённом диске воркера."""

import asyncio
import fcntl
import logging
import math
import os
import re
import struct
import tempfile
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from hashlib import sha256
from pathlib import Path
from time import time

log = logging.getLogger(__name__)
_MAX_BYTES = 1_000_032


class FileCache:
    """Хранит успешные результаты с TTL и атомарной заменой файлов с правами 0600."""

    def __init__(self, root: Path) -> None:
        """Запоминает каталог постоянного тома; ключи сохраняет только как SHA-256."""
        self.root = root

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        """Сериализует публикацию и удаление между процессами без дополнительных файлов."""
        descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def _remove_expired(self, path: Path) -> None:
        """Под блокировкой заново проверяет срок, чтобы сохранить конкурентную замену."""
        with self._exclusive():
            try:
                with path.open("rb") as stream:
                    header = stream.read(8)
                    size = os.fstat(stream.fileno()).st_size
            except FileNotFoundError:
                return
            if len(header) == 8 and 8 < size <= _MAX_BYTES + 8:
                expires = struct.unpack("!d", header)[0]
                if math.isfinite(expires) and expires > time():
                    return
            path.unlink(missing_ok=True)

    def prune(self) -> None:
        """Проверяет только записи формата SHA-256, не затрагивая временные файлы и ссылки."""
        if not self.root.is_dir():
            return
        with os.scandir(self.root) as entries:
            for entry in entries:
                if re.fullmatch("[0-9a-f]{64}", entry.name) and entry.is_file(follow_symlinks=False):
                    self._remove_expired(Path(entry.path))

    async def maintain(self) -> None:
        """Очищает кэш при старте и раз в час, повторяя попытку при сбоях тома."""
        while True:
            try:
                await asyncio.to_thread(self.prune)
            except OSError as exc:
                log.warning("Не удалось очистить кэш: %s", type(exc).__name__)
            await asyncio.sleep(3600)

    async def get(self, key: str) -> bytes | None:
        """Возвращает действующую запись; сбой диска не прерывает обработку заявки."""
        try:
            return await asyncio.to_thread(self._read, key)
        except OSError as error:
            log.warning("Кэш недоступен при чтении: %s", type(error).__name__)
            return None

    def _read(self, key: str) -> bytes | None:
        """Проверяет срок и размер, удаляя истёкшую или повреждённую запись."""
        path = self.root / sha256(key.encode()).hexdigest()
        try:
            with path.open("rb") as stream:
                raw = stream.read(_MAX_BYTES + 9)
        except FileNotFoundError:
            return None
        if 8 < len(raw) <= _MAX_BYTES + 8:
            expires = struct.unpack("!d", raw[:8])[0]
            if math.isfinite(expires) and expires > time():
                return raw[8:]
        self._remove_expired(path)
        return None

    async def set(
        self,
        key: str,
        value: bytes,
        ttl: int,
    ) -> None:
        """Сохраняет непустой результат на ttl секунд, игнорируя сбой диска."""
        if not value or len(value) > _MAX_BYTES or ttl <= 0:
            return
        try:
            await asyncio.to_thread(self._write, key, value, ttl)
        except OSError as error:
            log.warning("Кэш недоступен при записи: %s", type(error).__name__)

    def _write(
        self,
        key: str,
        value: bytes,
        ttl: int,
    ) -> None:
        """Публикует готовую запись через replace; незавершённый файл недоступен читателю."""
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination = self.root / sha256(key.encode()).hexdigest()
        descriptor, name = tempfile.mkstemp(prefix=".cache-", dir=self.root)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(struct.pack("!d", time() + ttl) + value)
            with self._exclusive():
                os.replace(name, destination)
        finally:
            Path(name).unlink(missing_ok=True)


@asynccontextmanager
async def managed_cache(root: Path) -> AsyncIterator[FileCache]:
    """Привязывает фоновую уборку к жизненному циклу владельца тома."""
    cache = FileCache(root)
    async with asyncio.TaskGroup() as group:
        task = group.create_task(cache.maintain())
        try:
            yield cache
        finally:
            task.cancel()
