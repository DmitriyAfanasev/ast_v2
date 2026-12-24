"""Ручная проверка поиска без почты и формирования КП."""

import asyncio
import logging
import os
import shutil
from pathlib import Path

from app.core.config import get_settings
from app.domain.schemas import CarSearchFilters
from app.providers.base import ProviderUnavailable
from app.providers.registry import get_provider


async def main() -> None:
    """Запускает реальный поиск на двух площадках и в Автонике."""
    os.environ["LEASING_SEARCH_MODE"] = "browser_agent"
    if os.name == "nt":
        os.environ.setdefault(
            "BROWSER_EXECUTABLE_PATH",
            "C:/Program Files/Google/Chrome/Application/chrome.exe",
        )
        npm = Path(shutil.which("codex.cmd") or "codex").parent
        native = next((npm / "node_modules/@openai/codex").rglob("codex.exe"), None)
        os.environ.setdefault("CODEX_EXECUTABLE", str(native or "codex.cmd"))
    os.environ["BROWSER_HEADLESS"] = "true"
    get_settings.cache_clear()
    filters = CarSearchFilters(brand="BMW", model="X5", year_from=2020, limit=2)
    failed = False
    for name in ("codex", "avtonika"):
        try:
            rows = await get_provider(name).search(filters)
            print(name, len(rows), flush=True)
            for item in rows[:3]:
                print(item.source, item.year, item.price, item.source_url, flush=True)
        except (ProviderUnavailable, TimeoutError) as exc:
            failed = True
            print(name, type(exc).__name__, flush=True)
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main())
