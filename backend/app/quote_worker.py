"""FastStream consumer и отправка outbox; повторная доставка допустима."""

import asyncio
import logging
import os
import socket
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import cache, partial
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from dishka import AsyncContainer, Provider, Scope, make_async_container, provide
from faststream import FastStream
from faststream.middlewares.acknowledgement.config import AckPolicy
from faststream.redis import RedisBroker, RedisMessage, StreamSub
from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import OfferPricing, RuntimeSettings, Settings
from app.core.logging import configure_logging, log_context
from app.domain.errors import InvalidInput
from app.infra.container import ApplicationProvider
from app.infra.file_cache import FileCache, managed_cache
from app.infra.files import LocalFiles
from app.infra.listings import DirectListingProcessor
from app.infra.models import QuoteOutbox
from app.infra.postgres import PostgresQuotes
from app.infra.redis_adapters import RedisCache, StreamQueue, trim_confirmed
from app.providers.avito import AvitoProvider
from app.quotes.ports import Files, ListingProcessor
from app.quotes.service import QuoteService
from app.services.cover_cache import CoverCache

if __name__ == "__main__":
    configure_logging("quote_worker")

log = logging.getLogger("app.quote_worker")
consumer_group = "ast-quote-workers"


class WorkerSettings(RuntimeSettings):
    """Настройки очереди, читаемые при запуске воркера."""

    quote_worker_concurrency: int = 1
    quote_pending_idle_ms: int = 300_000

    @property
    def concurrency(self) -> int:
        """Ограничивает число одновременных обработчиков диапазоном от одного до четырёх."""
        return max(1, min(4, self.quote_worker_concurrency))


@dataclass(frozen=True)
class QuoteMessage:
    """Содержит идентификатор заявки и ожидаемую попытку обработки."""

    quote_id: UUID
    attempt: int

    @classmethod
    def from_payload(cls, body: Mapping[str, Any]) -> "QuoteMessage":
        """Разбирает сообщение очереди и отклоняет некорректные идентификатор и попытку."""
        try:
            quote_id = UUID(str(body["quote_id"]))
            raw_attempt = body["attempt"]
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidInput("Некорректное сообщение очереди заявок") from exc
        if isinstance(raw_attempt, bool) or not isinstance(raw_attempt, (int, str)):
            raise InvalidInput("Некорректное сообщение очереди заявок")
        try:
            attempt = int(raw_attempt)
        except ValueError as exc:
            raise InvalidInput("Некорректное сообщение очереди заявок") from exc
        if attempt < 1:
            raise InvalidInput("Некорректное сообщение очереди заявок")
        return cls(quote_id, attempt)


OUTBOX_BATCH = 20


async def publish_outbox(container: AsyncContainer, queue: StreamQueue) -> int:
    """Публикует неотправленные задания outbox и фиксирует время публикации."""
    async with container() as scope:
        session = await scope.get(AsyncSession)
        async with session.begin():
            rows = (
                await session.scalars(
                    select(QuoteOutbox)
                    .where(QuoteOutbox.published_at.is_(None))
                    .order_by(QuoteOutbox.id)
                    .with_for_update(skip_locked=True)
                    .limit(OUTBOX_BATCH)
                )
            ).all()
            attempts: dict[UUID, list[int]] = {}
            for row in rows:
                attempts.setdefault(row.quote_id, []).append(row.attempt)

            async def send(quote_id: UUID, numbers: list[int]) -> None:
                """Сохраняет порядок попыток одной заявки при независимой отправке остальных."""
                for number in numbers:
                    await queue.publish(quote_id, number)

            results = await asyncio.gather(
                *(send(key, numbers) for key, numbers in attempts.items()),
                return_exceptions=True,
            )
            # До отката дожидаемся всех публикаций. Частичный успех допускает повторную доставку.
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            if rows:
                await session.execute(
                    update(QuoteOutbox)
                    .where(QuoteOutbox.id.in_([row.id for row in rows]))
                    .values(published_at=func.now()),
                )
            return len(rows)


async def publish_outbox_forever(container: AsyncContainer, queue: StreamQueue) -> None:
    """Повторяет публикацию outbox с паузой после временного сбоя хранилища."""
    while True:
        try:
            if await publish_outbox(container, queue) < OUTBOX_BATCH:
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Ошибка отправки outbox; повтор через 5 секунд")
            await asyncio.sleep(5)


async def maintain_queue(redis: Redis, runtime: RuntimeSettings) -> None:
    """Раз в час измеряет размер потока и при заданном сроке удаляет подтверждённое."""
    while True:
        try:
            removed = await trim_confirmed(
                redis,
                runtime.queue_stream,
                runtime.quote_queue_retention_days,
            )
            if removed:
                log.info("Удалено подтверждённых записей очереди КП: %s", removed)
        except RedisError:
            log.warning("Не удалось очистить очередь КП, повтор через час", exc_info=True)
        try:
            length = await redis.xlen(runtime.queue_stream)
            persistence = await redis.info("persistence")
            log.info(
                "Очередь КП entries=%s retention_days=%s redis_aof_bytes=%s",
                length,
                runtime.quote_queue_retention_days,
                persistence.get("aof_current_size"),
            )
        except RedisError:
            log.warning("Не удалось измерить размер очереди КП", exc_info=True)
        await asyncio.sleep(3600)


async def acquire_quote_lock(session: AsyncSession, quote_id: UUID) -> bool:
    """Пытается взять неблокирующую advisory-блокировку заявки на текущем соединении."""
    return bool(
        await session.scalar(
            select(
                func.pg_try_advisory_lock(
                    func.hashtextextended(f"quote:{quote_id}", 0),
                )
            )
        )
    )


async def release_quote_lock(session: AsyncSession, quote_id: UUID) -> None:
    """Снимает advisory-блокировку заявки, если она принадлежала этому соединению."""
    await session.execute(
        select(
            func.pg_advisory_unlock(
                func.hashtextextended(f"quote:{quote_id}", 0),
            )
        )
    )


@dataclass
class QuoteWorker:
    """Обрабатывает доставки очереди в отдельной сессии и удерживает блокировку заявки."""

    container: AsyncContainer
    processor: ListingProcessor
    files: Files
    redis: Redis
    group: str = consumer_group
    limit: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(WorkerSettings().concurrency))

    async def handle(self, body: Mapping[str, Any], message: RedisMessage) -> None:
        """Обрабатывает одну доставку и подтверждает её только после фиксации результата."""
        parsed = QuoteMessage.from_payload(body)
        with log_context(quote_id=str(parsed.quote_id), attempt=parsed.attempt):
            # Блокировка сеанса сохраняется при commit и снимается при гибели воркера.
            async with self.limit, self.container() as lock_scope:
                lock_session = await lock_scope.get(AsyncSession)
                if not await acquire_quote_lock(lock_session, parsed.quote_id):
                    # Оставляем доставку неподтверждённой: текущий владелец может упасть
                    # до ACK, а восстановление повторит попытку без занятия слота.
                    log.info(
                        "Заявка %s уже обрабатывается; повторим восстановление позже",
                        parsed.quote_id,
                    )
                    return
                try:
                    async with self.container() as work_scope:
                        repo = await work_scope.get(PostgresQuotes)
                        service = QuoteService(repo, self.processor, self.files)
                        await service.process(parsed.quote_id, parsed.attempt)
                    await message.ack(self.redis, self.group)  # type: ignore[call-arg]
                finally:
                    await release_quote_lock(lock_session, parsed.quote_id)


@dataclass
class _ApplicationState:
    """Хранит собранный воркер в пределах процесса."""

    worker: QuoteWorker | None = None


state = _ApplicationState()


def require_worker() -> QuoteWorker:
    """Возвращает собранный воркер или сообщает, что приложение ещё не запущено."""
    if state.worker is None:
        raise RuntimeError("Воркер заявок не инициализирован")
    return state.worker


class WorkerProvider(Provider):
    """Создаёт общие адаптеры воркера и закрывает их при остановке."""

    @provide(scope=Scope.APP)
    async def avito(self, settings: Settings) -> AsyncIterator[AvitoProvider]:
        """Открывает браузер Авито по требованию и закрывает его при остановке воркера."""
        provider = AvitoProvider(settings)
        try:
            yield provider
        finally:
            await provider.aclose()


@asynccontextmanager
async def lifespan(runtime: WorkerSettings, broker: RedisBroker) -> AsyncIterator[None]:
    """Создаёт общие ресурсы воркера и освобождает их при остановке."""
    container = make_async_container(ApplicationProvider(), WorkerProvider())
    try:
        queue = StreamQueue(broker, runtime.queue_stream)
        redis = Redis.from_url(runtime.queue_url)
        try:
            try:
                await redis.xgroup_create(
                    runtime.queue_stream, consumer_group, id="0", mkstream=True
                )
            except ResponseError as exc:
                if "BUSYGROUP" not in str(exc):
                    raise
            files = await container.get(LocalFiles)
            async with managed_cache(files.root / ".result-cache") as cache:
                worker = QuoteWorker(
                    container=container,
                    processor=DirectListingProcessor(
                        pricing=await container.get(OfferPricing),
                        avito=await container.get(AvitoProvider),
                        cover_cache=CoverCache(cache, legacy=RedisCache(redis)),
                        analysis_cache=cache,
                        reference_cache=FileCache(
                            Path(os.getenv("STORAGE_PATH", "/data/documents")) / ".result-cache"
                        ),
                    ),
                    files=files,
                    redis=redis,
                    limit=asyncio.Semaphore(runtime.concurrency),
                )
                state.worker = worker
                tasks = [asyncio.create_task(publish_outbox_forever(container, queue))]
                tasks.append(asyncio.create_task(maintain_queue(redis, runtime)))
                try:
                    yield
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    state.worker = None
        finally:
            await redis.aclose()
    finally:
        await container.close()


async def handle_quote(body: dict[str, Any], message: RedisMessage) -> None:
    """Передаёт доставку собранному воркеру заявок."""
    await require_worker().handle(body, message)


def create_app() -> FastStream:
    """Создаёт приложение и обе подписки с настройками очереди из текущего окружения."""
    runtime = WorkerSettings()
    consumer = f"{socket.gethostname()}-{uuid4().hex}"
    broker = RedisBroker(runtime.queue_url, logger=logging.getLogger("faststream.ast.redis"))
    application = FastStream(broker, lifespan=partial(lifespan, runtime, broker), logger=log)
    streams = (
        StreamSub(runtime.queue_stream, group=consumer_group, consumer=consumer),
        StreamSub(
            runtime.queue_stream,
            group=consumer_group,
            consumer=consumer + "-recovery",
            min_idle_time=runtime.quote_pending_idle_ms,
        ),
    )
    for stream in streams:
        broker.subscriber(
            stream=stream,
            ack_policy=AckPolicy.MANUAL,
            max_workers=runtime.concurrency,
        )(handle_quote)
    return application


@cache
def _default_app() -> FastStream:
    """Сохраняет единственный экземпляр для прежней точки входа FastStream."""
    return create_app()


def __getattr__(name: str) -> FastStream:
    """Поддерживает импорт app без создания подписок при загрузке модуля."""
    if name == "app":
        return _default_app()
    raise AttributeError(name)


if __name__ == "__main__":
    asyncio.run(create_app().run())
