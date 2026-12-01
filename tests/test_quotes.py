from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.api.main import app
from app.infra.files import LocalFiles
from app.infra.listings import resolve_link
from app.quotes.models import Quote, QuoteError, Status
from app.quotes.service import QuoteService


class MemoryQuotes:
    def __init__(self):
        self.item = None
        self.outbox = []

    async def create(self, url, platform):
        now = datetime.now(UTC)
        self.item = Quote(uuid4(), url, platform, Status.QUEUED, 1, now, now)
        self.outbox.append(1)
        return self.item

    async def get(self, quote_id):
        return self.item if self.item and self.item.id == quote_id else None

    async def retry(self, quote_id):
        if self.item and self.item.id == quote_id and self.item.status == Status.FAILED:
            self.item = replace(
                self.item, status=Status.QUEUED, attempt=self.item.attempt + 1, error=None
            )
            self.outbox.append(self.item.attempt)
            return self.item

    async def begin(self, quote_id, attempt):
        q = await self.get(quote_id)
        if q and q.attempt == attempt and q.status in (Status.QUEUED, Status.PROCESSING):
            self.item = replace(q, status=Status.PROCESSING)
            return self.item

    async def complete(self, quote_id, attempt, key):
        self.item = replace(self.item, status=Status.READY, result_key=key)

    async def fail(self, quote_id, attempt, message, retry):
        self.item = replace(
            self.item,
            status=Status.QUEUED if retry else Status.FAILED,
            attempt=attempt + int(retry),
            error=message,
        )
        if retry:
            self.outbox.append(self.item.attempt)


class Processor:
    def __init__(self):
        self.calls = 0
        self.error = None

    async def prepare(self, url, platform):
        self.calls += 1
        if self.error:
            raise self.error
        return b"%PDF-test"


@pytest.mark.asyncio
async def test_create_process_download_and_duplicate(tmp_path):
    repo, processor, files = MemoryQuotes(), Processor(), LocalFiles(str(tmp_path))
    app.state.repo, app.state.files = repo, files
    service = QuoteService(repo, processor, files)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/quotes", json={"url": "https://auto.drom.ru/toyota/camry/12345678.html"}
        )
        assert response.status_code == 202
        quote = repo.item
        assert (await client.get(f"/api/quotes/{quote.id}")).json()["status"] == "queued"
        await service.process(quote.id, 1)
        await service.process(quote.id, 1)
        assert processor.calls == 1
        pdf = await client.get(f"/api/quotes/{quote.id}/pdf")
        assert pdf.status_code == 200 and pdf.content == b"%PDF-test"


@pytest.mark.asyncio
async def test_failed_retry_and_temporary_limit(tmp_path):
    repo, processor = MemoryQuotes(), Processor()
    service = QuoteService(repo, processor, LocalFiles(str(tmp_path)), max_attempts=2)
    quote = await service.create("url", "drom")
    processor.error = QuoteError("Площадка временно недоступна", temporary=True)
    await service.process(quote.id, 1)
    assert repo.item.status == Status.QUEUED and repo.outbox == [1, 2]
    await service.process(quote.id, 2)
    assert repo.item.status == Status.FAILED and repo.item.error
    processor.error = None
    await repo.retry(quote.id)
    await service.process(quote.id, 3)
    assert repo.item.status == Status.READY


@pytest.mark.parametrize(
    "url",
    [
        "http://auto.ru/",
        "https://localhost/",
        "https://auto.ru@127.0.0.1/",
        "https://auto.ru/cars/",
        "https://auto.drom.ru/search/",
    ],
)
def test_unsupported_links(url):
    with pytest.raises(ValueError):
        resolve_link(url)


def test_link_normalization():
    assert resolve_link("https://auto.drom.ru/toyota/camry/12345678.html?utm_source=x")[0] == "drom"
    assert resolve_link("https://auto.ru/cars/used/sale/bmw/x5/123456789-abcdef/")[0] == "auto_ru"


@pytest.mark.asyncio
async def test_provider_restricted_and_unavailable(monkeypatch):
    from app.infra.listings import DirectListingProcessor
    from app.providers.base import ProviderAccessRestricted, ProviderRequestRejected

    class DeniedProvider:
        def __init__(self, **kwargs):
            pass

        async def get_listing_by_url(self, url):
            raise ProviderAccessRestricted("secret details")

    monkeypatch.setattr("app.infra.listings.DromProvider", DeniedProvider)
    with pytest.raises(QuoteError, match="CAPTCHA") as error:
        await DirectListingProcessor().prepare(
            "https://auto.drom.ru/toyota/camry/12345678.html", "drom"
        )
    assert not error.value.temporary

    class MissingProvider(DeniedProvider):
        async def get_listing_by_url(self, url):
            raise ProviderRequestRejected("secret details", status_code=404)

    monkeypatch.setattr("app.infra.listings.DromProvider", MissingProvider)
    with pytest.raises(QuoteError, match="удалено"):
        await DirectListingProcessor().prepare(
            "https://auto.drom.ru/toyota/camry/12345678.html", "drom"
        )


@pytest.mark.asyncio
async def test_pinned_transport_rejects_private_dns(monkeypatch):
    import asyncio
    import socket
    from app.infra.listings import PinnedTransport

    async def lookup(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    transport = PinnedTransport()
    try:
        with pytest.raises(httpx.RequestError):
            await transport.handle_async_request(httpx.Request("GET", "https://auto.ru/cars/"))
    finally:
        await transport.aclose()


@pytest.mark.asyncio
async def test_auto_ru_browser_rejects_private_dns(monkeypatch):
    import asyncio
    import socket

    from app.infra.listings import DirectListingProcessor

    async def lookup(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    with pytest.raises(QuoteError, match="Не удалось получить объявление"):
        await DirectListingProcessor().prepare(
            "https://auto.ru/cars/used/sale/bmw/x5/123456789-abcdef/", "auto_ru"
        )


@pytest.mark.asyncio
async def test_auto_ru_browser_reports_captcha(monkeypatch):
    import asyncio
    import socket

    from app.infra.listings import DirectListingProcessor
    from app.providers.base import ProviderAccessRestricted

    async def lookup(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]

    class Browser:
        def __init__(self, *, pinned_ip):
            assert pinned_ip == "8.8.8.8"

        async def load(self, url):
            raise ProviderAccessRestricted("CAPTCHA")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    monkeypatch.setattr("app.infra.listings.VisibleAutoRuLoader", Browser)
    with pytest.raises(QuoteError, match="CAPTCHA") as error:
        await DirectListingProcessor().prepare(
            "https://auto.ru/cars/used/sale/bmw/x5/123456789-abcdef/", "auto_ru"
        )
    assert not error.value.temporary
