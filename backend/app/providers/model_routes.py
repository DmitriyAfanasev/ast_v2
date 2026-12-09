"""Resolve marketplace model routes from links published on a brand page."""

import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup


def _key(value: str) -> str:
    """Нормализует название марки или модели для сравнения."""
    return re.sub(r"[\s_-]+", "", value.casefold())


def find_model_route(html: str, *, brand: str, model: str, provider: str) -> str | None:
    """Ищет опубликованный площадкой маршрут модели в HTML."""
    host = "auto.drom.ru" if provider == "drom" else "auto.ru"
    base = f"https://{host}/"
    wanted = _key(model)
    found = set()
    for link in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        parts = urlsplit(urljoin(base, str(link["href"])))
        if parts.scheme != "https" or parts.netloc != host:
            continue
        if provider == "drom":
            match = re.fullmatch(rf"/(?:[a-z0-9-]+/)?{re.escape(brand)}/([a-z0-9_-]+)/", parts.path)
        else:
            match = re.fullmatch(
                rf"/(?:[a-z0-9_-]+/)?cars/{re.escape(brand)}/([a-z0-9_-]+)/(?:all|used|new)/",
                parts.path,
            )
        if not match:
            continue
        name = link.get_text(" ", strip=True)
        normalized = _key(name)
        if normalized not in {wanted, _key(brand) + wanted}:
            continue
        slug = match[1]
        if provider == "drom":
            found.add(f"{base}{brand}/{slug}/")
        else:
            found.add(f"{base}cars/{brand}/{slug}/")
    return found.pop() if len(found) == 1 else None
