"""Атомарная запись результатов в отдельный постоянный каталог."""

import asyncio
import logging
import os
import re
import tempfile
from functools import lru_cache
from pathlib import Path
from uuid import UUID

from app.documents.edit_equipment import EquipmentEditError, edit_equipment, read_equipment
from app.infra.file_lock import exclusive_file
from app.quotes.models import EquipmentVersionConflict


log = logging.getLogger(__name__)


def _publish(path: Path, content: bytes) -> os.stat_result:
    """Публикует готовый файл и возвращает версию временного файла до переименования."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".quote-")
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        version = os.stat(name)
        os.replace(name, path)
        return version
    finally:
        Path(name).unlink(missing_ok=True)


def _remember_count(path: Path, version: os.stat_result, count: int) -> None:
    """Потеря подсказки для API не мешает выпуску или замене самого документа."""
    try:
        current = path.stat()
        if not os.path.samestat(version, current) or version.st_mtime_ns != current.st_mtime_ns:
            return
        record = f"{current.st_ino} {current.st_mtime_ns} {current.st_ctime_ns} {current.st_size}"
        _publish(path.with_suffix(".count"), f"{record} {count}".encode("ascii"))
    except OSError:
        log.warning("Не удалось сохранить число опций для %s", path.name)


@lru_cache(maxsize=2048)
def _equipment_count(path: Path, version: tuple[int, int, int, int]) -> int:
    """Запоминает только число напечатанных опций конкретной версии PDF, без его содержимого."""
    try:
        with path.with_suffix(".count").open("rb") as file:
            *saved, count = map(int, file.read(160).split())
        if tuple(saved) == version and count >= 0:
            return count
    except (OSError, ValueError):
        pass
    equipment, _ = read_equipment(path.read_bytes())
    return len(equipment)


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
            path = self.root / key
            version = _publish(path, content)
            try:
                options, _ = read_equipment(content)
            except (EquipmentEditError, RuntimeError, ValueError):
                return
            _remember_count(path, version, len(options))

        await asyncio.to_thread(write)
        return key

    def _path(self, key: str) -> Path:
        """Разрешает только ключи файлов КП внутри хранилища."""
        if not re.fullmatch(r"[0-9a-f-]{36}-[1-9][0-9]*\.pdf", key):
            raise ValueError("Некорректный ключ файла")
        return self.root / key

    async def read(self, key: str) -> bytes:
        """Читает PDF по проверенному ключу."""
        return await asyncio.to_thread(self._path(key).read_bytes)

    async def equipment_count(self, key: str) -> int:
        """Считает опции при первом чтении и после замены PDF любым процессом."""
        path = self._path(key)

        def count() -> int:
            """Проверяет версию на диске до обращения к кэшу."""
            stat = path.stat()
            version = (stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
            return _equipment_count(path, version)

        return await asyncio.to_thread(count)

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
        path = self._path(key)
        with exclusive_file(self.root / (key + ".lock")):
            content = path.read_bytes()
            _, current = read_equipment(content)
            if current != version:
                raise EquipmentVersionConflict
            updated = edit_equipment(content, equipment)
            options, digest = read_equipment(updated)
            snapshot = _publish(path, updated)
            _remember_count(path, snapshot, len(options))
            return options, digest
