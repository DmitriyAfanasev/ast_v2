"""Атомарная запись результатов в отдельный постоянный каталог."""

import asyncio
import os
import re
import tempfile
from pathlib import Path
from uuid import UUID


class LocalFiles:
    def __init__(self, root: str):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    async def save(self, quote_id: UUID, attempt: int, content: bytes) -> str:
        key = f"{quote_id}-{attempt}.pdf"

        def write():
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
        if not re.fullmatch(r"[0-9a-f-]{36}-[1-9][0-9]*\.pdf", key):
            raise ValueError("Некорректный ключ файла")
        return await asyncio.to_thread((self.root / key).read_bytes)
