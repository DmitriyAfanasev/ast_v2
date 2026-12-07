"""FastStream consumer и отправка outbox; повторная доставка допустима."""

import asyncio
import logging
import os
import socket
from contextlib import asynccontextmanager, suppress
from typing import Any
from uuid import UUID, uuid4

from dishka import make_async_container
from faststream import FastStream
from faststream.middlewares.acknowledgement.config import AckPolicy
from faststream.redis import RedisBroker, RedisMessage, StreamSub
from redis.asyncio import Redis
from redis.exceptions import ResponseError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import configure_logging, log_context
from app.infra.container import ApplicationProvider
from app.infra.files import LocalFiles
from app.infra.listings import DirectListingProcessor
from app.infra.models import QuoteOutbox
from app.infra.postgres import PostgresQuotes
from app.infra.redis_adapters import StreamQueue
from app.infra.runtime import queue_url, stream_name
from app.quotes.service import QuoteService

if __name__ == "__main__":
    configure_logging("quote_worker")

log = logging.getLogger("app.quote_worker")
broker = RedisBroker(queue_url(), logger=logging.getLogger("faststream.ast.redis"))
state: dict[str, Any] = {}
concurrency = max(1, min(4, int(os.getenv("QUOTE_WORKER_CONCURRENCY", "1"))))
processing_limit = asyncio.Semaphore(concurrency)


async def publish_outbox():
    while True:
        try:
            async with state["container"]() as scope:
                session = await scope.get(AsyncSession)
                async with session.begin():
                    rows = (
                        await session.scalars(
                            select(QuoteOutbox)
                            .where(QuoteOutbox.published_at.is_(None))
                            .order_by(QuoteOutbox.id)
                            .with_for_update(skip_locked=True)
                            .limit(20)
                        )
                    ).all()
                    for row in rows:
                        await state["queue"].publish(row.quote_id, row.attempt)
                        row.published_at = await session.scalar(select(func.now()))
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Ошибка отправки outbox; повтор через 5 секунд")
            await asyncio.sleep(5)


@asynccontextmanager
async def lifespan():
    container = make_async_container(ApplicationProvider())
    try:
        state["container"] = container
        state["processor"] = DirectListingProcessor()
        state["files"] = LocalFiles(os.getenv("QUOTE_FILES_PATH", "/data/quotes"))
        state["queue"] = StreamQueue(broker, stream_name())
        redis = Redis.from_url(queue_url())
        try:
            try:
                await redis.xgroup_create(stream_name(), "ast-quote-workers", id="0", mkstream=True)
            except ResponseError as exc:
                if "BUSYGROUP" not in str(exc):
                    raise
            state["redis"] = redis
            task = asyncio.create_task(publish_outbox())
            try:
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        finally:
            await redis.aclose()
    finally:
        await container.close()


app = FastStream(broker, lifespan=lifespan, logger=log)


# FastStream использует отдельные читатели для новых и зависших сообщений.
consumer = f"{socket.gethostname()}-{uuid4().hex}"


@broker.subscriber(
    stream=StreamSub(stream_name(), group="ast-quote-workers", consumer=consumer),
    ack_policy=AckPolicy.MANUAL,
    max_workers=concurrency,
)
@broker.subscriber(
    stream=StreamSub(
        stream_name(),
        group="ast-quote-workers",
        consumer=consumer + "-recovery",
        min_idle_time=int(os.getenv("QUOTE_PENDING_IDLE_MS", "300000")),
    ),
    ack_policy=AckPolicy.MANUAL,
    max_workers=concurrency,
)
async def handle_quote(body: dict, message: RedisMessage):
    quote_id, attempt = UUID(body["quote_id"]), int(body["attempt"])
    with log_context(quote_id=str(quote_id), attempt=attempt):
        # Блокировка сеанса сохраняется при commit и снимается при гибели воркера.
        async with processing_limit, state["container"]() as lock_scope:
            lock_session = await lock_scope.get(AsyncSession)
            lock = str(quote_id)
            acquired = await lock_session.scalar(
                select(func.pg_try_advisory_lock(func.hashtextextended(lock, 0)))
            )
            if not acquired:
                # Keep the delivery pending: the current owner may still crash before ACK.
                # A later recovery pass can safely try again without occupying a worker slot.
                log.info("Заявка %s уже обрабатывается; повторим восстановление позже", quote_id)
                return
            try:
                async with state["container"]() as work_scope:
                    repo = await work_scope.get(PostgresQuotes)
                    service = QuoteService(repo, state["processor"], state["files"])
                    await service.process(quote_id, attempt)
                await message.ack(state["redis"], "ast-quote-workers")  # type: ignore[call-arg]
            finally:
                await lock_session.execute(select(func.pg_advisory_unlock(func.hashtextextended(lock, 0))))


if __name__ == "__main__":
    asyncio.run(app.run())
