"""Необязательный постоянный кэш результатов на подключённом диске воркера."""

import asyncio
import logging
import math
import os
import struct
import tempfile
from hashlib import sha256
from pathlib import Path
from time import time

log = logging.getLogger(__name__)
_MAX_BYTES = 1_000_000


class FileCache:
    """Хранит успешные результаты с TTL и атомарной заменой файлов с правами 0600."""

    def __init__(self, root: Path) -> None:
        """Запоминает каталог постоянного тома; ключи сохраняет только как SHA-256."""
        self.root = root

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
        path.unlink(missing_ok=True)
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
            os.replace(name, destination)
        finally:
            Path(name).unlink(missing_ok=True)
