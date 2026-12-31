"""Интеграционные тесты запускаются только против выделенных тестовых сервисов."""

import asyncio
import os
from contextlib import suppress
from decimal import Decimal
from uuid import UUID, uuid4

import app.quote_worker as worker
import asyncpg
import pytest
from app.infra.container import ApplicationProvider
from app.infra.postgres import PostgresQuotes
from app.infra.redis_adapters import StreamQueue, trim_confirmed
from app.quotes.models import PreparedQuote, QuoteStage, Status, VehicleInfo
from dishka import make_async_container
from faststream.redis import RedisBroker
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

DB = os.getenv("TEST_QUOTE_DATABASE_URL")
REDIS = os.getenv("TEST_QUOTE_REDIS_URL")


@pytest.mark.asyncio
@pytest.mark.skipif(not DB or not REDIS, reason="Нужны выделенные PostgreSQL и Redis")
async def test_outbox_and_recovery(monkeypatch, tmp_path):
    monkeypatch.setenv("QUOTE_DATABASE_URL", DB)
    monkeypatch.setenv("QUOTE_QUEUE_REDIS_URL", REDIS)
    monkeypatch.setenv("QUOTE_FILES_PATH", str(tmp_path))
    monkeypatch.setenv("QUOTE_QUEUE_STREAM", "test:queue:quotes")
    monkeypatch.setenv("QUOTE_PENDING_IDLE_MS", "100")
    app = worker.create_app()

    class Processor:
        prices = []

        async def prepare(
            self,
            url,
            platform,
            *,
            manual_price_rub=None,
            equipment=None,
            branding="ast",
            include_company_details: bool = False,
            report_stage=None,
            contacts=None,
        ):
            Processor.prices.append((url, manual_price_rub, include_company_details))
            await report_stage(QuoteStage.PREPARING_PHOTOS)
            return PreparedQuote(b"%PDF-integration", VehicleInfo("Toyota", "Camry", 2021))

    monkeypatch.setattr(worker, "build_direct_quote", lambda **kwargs: Processor())
    pool = await asyncpg.create_pool(DB)
    engine = create_async_engine(DB.replace("postgresql://", "postgresql+asyncpg://", 1))
    session = AsyncSession(engine, expire_on_commit=False)
    repo = PostgresQuotes(session)
    async with pool.acquire() as c:
        await c.execute(
            "TRUNCATE bot_results, quote_vehicles, quote_owners, quote_outbox, quotes",
        )
    redis = Redis.from_url(REDIS)
    await redis.delete("test:queue:quotes")
    await redis.xgroup_create("test:queue:quotes", "ast-quote-workers", id="0", mkstream=True)
    price = Decimal("1250000.57")
    quote = await repo.create(
        "https://auto.drom.ru/toyota/camry/12345678.html",
        "drom",
        manual_price_rub=price,
        include_company_details=True,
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
    broker = RedisBroker(REDIS)
    await broker.start()
    await StreamQueue(broker, "test:queue:quotes").publish(quote.id, 1)
    await redis.xreadgroup("ast-quote-workers", "dead", {"test:queue:quotes": ">"}, count=1)
    started = await repo.begin(quote.id, 1)
    assert started.processing_stage == QuoteStage.LOADING_LISTING
    await repo.set_stage(quote.id, 2, QuoteStage.ANALYZING_LISTING)
    assert (await repo.get(quote.id)).processing_stage == QuoteStage.LOADING_LISTING
    # The pending entry is the only delivery for this quote.
    async with pool.acquire() as c:
        await c.execute("UPDATE quote_outbox SET published_at=now() WHERE quote_id=$1", quote.id)
    second = await repo.create("https://auto.drom.ru/toyota/camry/12345679.html", "drom")

    third = await repo.create("https://auto.drom.ru/toyota/camry/12345680.html", "drom")
    delivery_started = asyncio.Event()

    class InterruptedQueue(StreamQueue):
        """Имитирует разрыв после записи в Redis, до фиксации транзакции outbox."""

        async def publish(self, quote_id: UUID, attempt: int) -> None:
            """Публикует реальное сообщение и прерывает транзакцию отправителя."""
            if quote_id == third.id:
                delivery_started.set()
                raise ConnectionError("До записи в Redis")
            await super().publish(quote_id, attempt)
            async with asyncio.timeout(3):
                await delivery_started.wait()
            raise ConnectionError("Потерян ответ Redis")

    container = make_async_container(ApplicationProvider())
    try:
        queue = InterruptedQueue(broker, "test:queue:quotes")
        with pytest.raises(ConnectionError, match="Потерян ответ Redis"):
            await worker.publish_outbox(container, queue)
        assert await redis.xlen("test:queue:quotes") == 2
        assert await pool.fetchval(
            "SELECT published_at IS NULL FROM quote_outbox WHERE quote_id=$1", third.id,
        )
        assert await pool.fetchval(
            "SELECT published_at IS NULL FROM quote_outbox WHERE quote_id=$1", second.id,
        )
    finally:
        await container.close()
        await broker.stop()
    task = asyncio.create_task(app.run())
    try:
        for _ in range(150):
            await asyncio.sleep(0.1)
            if (await repo.get(quote.id)).status == Status.READY and (
                await repo.get(second.id)
            ).status == Status.READY and (await repo.get(third.id)).status == Status.READY:
                break
        result = await repo.get(quote.id)
        assert result.status == Status.READY
        assert result.processing_stage == QuoteStage.SAVING_PDF
        assert result.processing_started_at == started.processing_started_at
        assert (
            result.processing_started_at
            <= result.search_finished_at
            <= result.processing_finished_at
        )
        search_finished_at = result.search_finished_at
        await repo.set_stage(quote.id, 1, QuoteStage.PREPARING_PHOTOS)
        assert (await repo.get(quote.id)).search_finished_at == search_finished_at
        assert (result.vehicle_make, result.vehicle_model, result.vehicle_year) == (
            "Toyota",
            "Camry",
            2021,
        )
        assert (tmp_path / result.result_key).read_bytes() == b"%PDF-integration"
        async with asyncio.timeout(5):
            while (await redis.xpending("test:queue:quotes", "ast-quote-workers"))["pending"]:
                await asyncio.sleep(0.05)
        async with pool.acquire() as connection:
            assert await connection.fetchval(
                "SELECT published_at IS NOT NULL FROM quote_outbox WHERE quote_id=$1",
                second.id,
            )
        assert (await repo.get(third.id)).status == Status.READY
        assert await redis.xlen("test:queue:quotes") == 4
        assert result.manual_price_rub == price
        assert sorted(Processor.prices) == [
            (quote.url, price, True), (second.url, None, False), (third.url, None, False),
        ]
        assert (await redis.xpending("test:queue:quotes", "ast-quote-workers"))["pending"] == 0

        # Остановка второго приложения не должна отключить обработчик первого.
        other = worker.create_app()
        async with other.lifespan_context():
            pass
        fourth = await repo.create("https://auto.drom.ru/toyota/camry/12345681.html", "drom")
        async with asyncio.timeout(6):
            while (await repo.get(fourth.id)).status != Status.READY:
                await asyncio.sleep(0.05)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await redis.aclose()
        await pool.close()
        await session.close()
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.skipif(not DB, reason="Нужен выделенный PostgreSQL")
async def test_quote_progress_and_timing_follow_current_attempt():
    engine = create_async_engine(DB.replace("postgresql://", "postgresql+asyncpg://", 1))
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            repo = PostgresQuotes(session)
            quote = await repo.create(
                "https://auto.drom.ru/toyota/camry/12345680.html",
                "drom",
                include_company_details=True,
            )
            started = await repo.begin(quote.id, 1)
            assert started.processing_stage == QuoteStage.LOADING_LISTING
            await repo.set_stage(
                quote.id, 1, QuoteStage.ANALYZING_LISTING, VehicleInfo("Toyota", "Camry", 2021),
            )
            await repo.set_stage(quote.id, 1, QuoteStage.PREPARING_PHOTOS, photo_seconds=12)
            found = await repo.get(quote.id)
            assert found.processing_started_at == started.processing_started_at
            assert started.processing_started_at <= found.search_finished_at
            assert found.processing_finished_at is None

            await repo.fail(quote.id, 1, "Ошибка PDF", retry=False)
            failed = await repo.get(quote.id)
            assert failed.search_finished_at == found.search_finished_at
            assert failed.photo_seconds == 12
            assert (failed.vehicle_make, failed.vehicle_model, failed.vehicle_year) == (
                "Toyota", "Camry", 2021,
            )
            assert failed.search_finished_at <= failed.processing_finished_at

            queued = await repo.retry(quote.id)
            assert queued.include_company_details
            assert queued.attempt == 2
            assert queued.photo_seconds is None
            assert queued.processing_stage is None
            assert queued.processing_started_at is None
            assert queued.search_finished_at is None
            assert queued.processing_finished_at is None
            await repo.begin(quote.id, 2)
            await repo.set_stage(quote.id, 1, QuoteStage.PREPARING_PHOTOS)
            restarted = await repo.get(quote.id)
            assert failed.processing_finished_at <= restarted.processing_started_at
            assert restarted.processing_stage == QuoteStage.LOADING_LISTING
            assert restarted.search_finished_at is None

            await repo.fail(quote.id, 2, "Площадка недоступна", retry=True)
            queued = await repo.get(quote.id)
            assert queued.attempt == 3
            assert queued.include_company_details
            assert queued.processing_started_at is None
            assert queued.search_finished_at is None
            assert queued.processing_finished_at is None
            await repo.begin(quote.id, 3)
            await repo.fail(quote.id, 3, "Площадка недоступна", retry=False)
            failed = await repo.get(quote.id)
            assert failed.processing_started_at <= failed.search_finished_at
            assert failed.search_finished_at == failed.processing_finished_at
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.skipif(not REDIS, reason="Нужен выделенный Redis")
async def test_retention_preserves_pending_unread_and_recent() -> None:
    """Медленная группа и зависшая доставка ограничивают уборку независимо от возраста."""
    stream = f"test:retention:{uuid4()}"
    async with Redis.from_url(REDIS) as redis:
        try:
            async with redis.pipeline() as batch:
                for i in range(1, 601):
                    batch.xadd(stream, {"job": i}, id=f"{i}-0")
                await batch.execute()
            await redis.xgroup_create(stream, "first", id="0")
            await redis.xgroup_create(stream, "second", id="0")
            await redis.xreadgroup("first", "a", {stream: ">"}, count=250, noack=True)
            await redis.xreadgroup("first", "a", {stream: ">"}, count=1)
            await redis.xreadgroup("first", "a", {stream: ">"}, noack=True)
            await redis.xreadgroup("second", "b", {stream: ">"}, count=450, noack=True)
            assert await trim_confirmed(redis, stream, 0) == 0
            assert await trim_confirmed(redis, stream, 7) > 0
            assert await redis.xrange(stream, "251-0", "251-0")
            await redis.xack(stream, "first", "251-0")
            assert await trim_confirmed(redis, stream, 7) > 0
            assert await redis.xrange(stream, "451-0", "451-0")
            recent = await redis.xadd(stream, {"job": "new"})
            await redis.xadd(stream, {"job": "last"})
            for group in ("first", "second"):
                await redis.xreadgroup(group, "worker", {stream: ">"}, noack=True)
            await trim_confirmed(redis, stream, 7)
            assert await redis.xrange(stream, recent, recent)
        finally:
            await redis.delete(stream)
