"""Интеграционные тесты запускаются только против выделенных тестовых сервисов."""

import asyncio
import os
from contextlib import suppress
from decimal import Decimal

import asyncpg
import pytest
from app.infra.postgres import PostgresQuotes
from app.quotes.models import PreparedQuote, Status, VehicleInfo
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

DB = os.getenv("TEST_QUOTE_DATABASE_URL")
REDIS = os.getenv("TEST_QUOTE_REDIS_URL")
pytestmark = pytest.mark.skipif(not DB or not REDIS, reason="Нужны выделенные PostgreSQL и Redis")


@pytest.mark.asyncio
async def test_outbox_and_recovery(monkeypatch, tmp_path):
    monkeypatch.setenv("QUOTE_DATABASE_URL", DB)
    monkeypatch.setenv("QUOTE_QUEUE_REDIS_URL", REDIS)
    monkeypatch.setenv("QUOTE_FILES_PATH", str(tmp_path))
    monkeypatch.setenv("QUOTE_QUEUE_STREAM", "test:queue:quotes")
    monkeypatch.setenv("QUOTE_PENDING_IDLE_MS", "100")
    import app.quote_worker as worker

    class Processor:
        prices = []

        async def prepare(self, url, platform, *, manual_price_rub=None):
            Processor.prices.append((url, manual_price_rub))
            return PreparedQuote(b"%PDF-integration", VehicleInfo("Toyota", "Camry", 2021))

    monkeypatch.setattr(worker, "DirectListingProcessor", Processor)
    pool = await asyncpg.create_pool(DB)
    engine = create_async_engine(DB.replace("postgresql://", "postgresql+asyncpg://", 1))
    session = AsyncSession(engine, expire_on_commit=False)
    repo = PostgresQuotes(session)
    async with pool.acquire() as c:
        await c.execute("TRUNCATE quote_vehicles, quote_owners, quote_outbox, quotes")
    redis = Redis.from_url(REDIS)
    await redis.delete("test:queue:quotes")
    await redis.xgroup_create("test:queue:quotes", "ast-quote-workers", id="0", mkstream=True)
    price = Decimal("1250000.57")
    quote = await repo.create(
        "https://auto.drom.ru/toyota/camry/12345678.html", "drom", manual_price_rub=price
    )
    async with pool.acquire() as c:
        assert (
            await c.fetchval(
                "SELECT count(*) FROM quote_outbox WHERE quote_id=$1 AND published_at IS NULL",
                quote.id,
            )
            == 1
        )
    # Simulate the former consumer dying after delivery. Use FastStream's envelope.
    from app.infra.redis_adapters import StreamQueue
    from faststream.redis import RedisBroker

    broker = RedisBroker(REDIS)
    await broker.start()
    await StreamQueue(broker, "test:queue:quotes").publish(quote.id, 1)
    await redis.xreadgroup("ast-quote-workers", "dead", {"test:queue:quotes": ">"}, count=1)
    await repo.begin(quote.id, 1)
    # The pending entry is the only delivery for this quote.
    async with pool.acquire() as c:
        await c.execute("UPDATE quote_outbox SET published_at=now() WHERE quote_id=$1", quote.id)
    second = await repo.create("https://auto.drom.ru/toyota/camry/12345679.html", "drom")
    await broker.stop()
    task = asyncio.create_task(worker.app.run())
    try:
        for _ in range(150):
            await asyncio.sleep(0.1)
            if (await repo.get(quote.id)).status == Status.READY and (
                await repo.get(second.id)
            ).status == Status.READY:
                break
        result = await repo.get(quote.id)
        assert result.status == Status.READY
        assert (result.vehicle_make, result.vehicle_model, result.vehicle_year) == (
            "Toyota", "Camry", 2021
        )
        assert (tmp_path / result.result_key).read_bytes() == b"%PDF-integration"
        await asyncio.sleep(0.5)
        assert result.manual_price_rub == price
        assert sorted(Processor.prices) == [(quote.url, price), (second.url, None)]
        assert (await redis.xpending("test:queue:quotes", "ast-quote-workers"))["pending"] == 0
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await redis.aclose()
        await pool.close()
        await session.close()
        await engine.dispose()
