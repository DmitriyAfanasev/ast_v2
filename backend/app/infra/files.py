"""Атомарная запись результатов в отдельный постоянный каталог."""

import asyncio
import fcntl
import os
import re
import tempfile
from pathlib import Path
from uuid import UUID

from app.documents.edit_equipment import edit_equipment, read_equipment
from app.quotes.models import EquipmentVersionConflict


class LocalFiles:
    """Хранит PDF в постоянном каталоге и атомарно заменяет файлы."""

    def __init__(self, root: str) -> None:
        """Создаёт корневой каталог, если он отсутствует."""
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    async def save(
        self,
        quote_id: UUID,
        attempt: int,
        content: bytes,
    ) -> str:
        """Пишет PDF через временный файл и возвращает ключ."""
        key = f"{quote_id}-{attempt}.pdf"

        def write() -> None:
            """Атомарно записывает содержимое на диск."""
            fd, name = tempfile.mkstemp(dir=self.root, prefix=".quote-")
            try:
                with os.fdopen(fd, "wb") as file:
                    file.write(content)
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(name, self.root / key)
            finally:
                if os.path.exists(name):
                    os.unlink(name)

        await asyncio.to_thread(write)
        return key

    async def read(self, key: str) -> bytes:
        """Читает PDF по ключу, отклоняя подозрительные имена."""
        if not re.fullmatch(r"[0-9a-f-]{36}-[1-9][0-9]*\.pdf", key):
            raise ValueError("Некорректный ключ файла")
        return await asyncio.to_thread((self.root / key).read_bytes)

    async def replace_equipment(
        self,
        key: str,
        equipment: list[str],
        version: str,
    ) -> tuple[list[str], str]:
        """Атомарно обновляет PDF при совпадении версии, блокируя параллельную запись."""
        return await asyncio.to_thread(self._replace_equipment, key, equipment, version)

    def _replace_equipment(
        self,
        key: str,
        equipment: list[str],
        version: str,
    ) -> tuple[list[str], str]:
        """Проверяет версию и заменяет файл под межпроцессной блокировкой."""
        if not re.fullmatch(r"[0-9a-f-]{36}-[1-9][0-9]*\.pdf", key):
            raise ValueError("Некорректный ключ файла")
        with (self.root / (key + ".lock")).open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path = self.root / key
            content = path.read_bytes()
            _, current = read_equipment(content)
            if current != version:
                raise EquipmentVersionConflict
            updated = edit_equipment(content, equipment)
            fd, name = tempfile.mkstemp(dir=self.root, prefix=".quote-")
            try:
                with os.fdopen(fd, "wb") as file:
                    file.write(updated)
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(name, path)
            finally:
                if os.path.exists(name):
                    os.unlink(name)
            return read_equipment(updated)
