"""Читает краткую справку из браузерной выдачи, не обходя капчу."""

import asyncio
import base64
import logging
import re
from dataclasses import dataclass
from time import monotonic
from typing import Literal
from urllib.parse import parse_qs, urlencode, urlsplit

from bs4 import BeautifulSoup
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

from app.domain.errors import InvalidListing
from app.domain.urls import validate_public_url
from app.services.reference_search import ReferenceAnswer

log = logging.getLogger(__name__)
type SearchEngine = Literal["bing", "google", "yandex"]
_ENGINES: dict[str, tuple[str, str, str]] = {
    "bing": ("https://www.bing.com/search", "q", ".b_ans, li.b_algo"),
    "google": ("https://www.google.com/search", "q", '[data-attrid="SGEAnswer"], div.MjjYud'),
    "yandex": ("https://yandex.ru/search/", "text", ".serp-item"),
}
_CHALLENGE = re.compile(r"вы не робот|подозрительный трафик|unusual traffic|verify you are human", re.I)
_AI = re.compile(r"обзор от ии|ответ алисы|ai overview|ai.generated|сгенерирован.{0,30}ии", re.I)


def reference_link(value: str) -> str | None:
    """Разворачивает ссылки поисковика, оставляя только публичный HTTPS-источник.

    :param value: Исходное значение для проверки.
    :returns: Ссылка на источник, если есть, иначе None.
    """
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.hostname == "www.bing.com" and parts.path == "/ck/a":
        encoded = parse_qs(parts.query).get("u", [""])[0]
        if not encoded.startswith("a1"):
            return None
        try:
            value = base64.urlsafe_b64decode(encoded[2:] + "=" * (-len(encoded[2:]) % 4)).decode()
        except (ValueError, UnicodeError):
            return None
    elif parts.path == "/url":
        value = parse_qs(parts.query).get("q", [""])[0]
    try:
        value = validate_public_url(value)
    except InvalidListing:
        return None
    host = urlsplit(value).hostname or ""
    if host in {"www.bing.com", "www.google.com", "yandex.ru"}:
        return None
    return value


def parse_reference(html: str, engine: SearchEngine) -> ReferenceAnswer | None:
    """Отличает ИИ-ответ от обычных выдержек и не принимает капчу за справку.

    :param html: Исходная разметка страницы.
    :param engine: Поисковая система для справочных запросов.
    :returns: Ответ со ссылкой на источник, если есть, иначе None.
    """
    soup = BeautifulSoup(html, "html.parser")
    if _CHALLENGE.search(soup.get_text(" ", strip=True)[:3000]):
        return None
    snippets: list[str] = []
    sources: list[str] = []
    has_ai = False
    for block in soup.select(_ENGINES[engine][2])[:10]:
        text = block.get_text(" ", strip=True)[:2000]
        links = [
            link for anchor in block.select("a[href]")
            if (link := reference_link(str(anchor.get("href", ""))))
        ]
        if not text or not links:
            continue
        has_ai |= bool(_AI.search(text))
        snippets.append(text)
        sources.extend(links)
    if not snippets:
        return None
    return ReferenceAnswer(
        text="\n".join(snippets)[:12000],
        sources=tuple(dict.fromkeys(sources))[:10],
        engine=engine,
        kind="ai_summary" if has_ai else "search_snippets",
    )


@dataclass(frozen=True)
class BrowserReferenceSearch:
    """Открывает одну выдачу с общим бюджетом 20 секунд и закрывает браузер.

    :ivar engine: Поисковая система для справочных запросов.
    :ivar executable_path: Путь к исполняемому файлу.
    """

    engine: SearchEngine = "bing"
    executable_path: str = "/usr/bin/chromium"

    async def search(self, query: str) -> ReferenceAnswer | None:
        """Ищет техническую справку; сетевой сбой или капча не останавливают заявку.

        :param query: Параметры запроса.
        :returns: Ответ со ссылкой на источник, если есть, иначе None.
        """
        base, parameter, _ = _ENGINES[self.engine]
        started = monotonic()
        try:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(
                    executable_path=self.executable_path,
                    headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                    timeout=5000,
                )
                try:
                    async with asyncio.timeout(20):
                        page = await browser.new_page(locale="ru-RU")
                        response = await page.goto(
                            base + "?" + urlencode({parameter: query}),
                            wait_until="domcontentloaded",
                            timeout=15000,
                        )
                        if response is None or response.status != 200:
                            return None
                        await page.wait_for_timeout(1500)
                        answer = parse_reference(await page.content(), self.engine)
                finally:
                    await browser.close()
        except (PlaywrightError, TimeoutError, OSError) as error:
            log.warning(
                "Браузерная справка недоступна engine=%s error=%s duration_seconds=%.1f",
                self.engine, type(error).__name__, monotonic() - started,
            )
            return None
        log.info(
            "Браузерная справка engine=%s result=%s duration_seconds=%.1f",
            self.engine, answer.kind if answer else "no_answer_or_challenge", monotonic() - started,
        )
        return answer
