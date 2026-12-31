"""FastStream consumer и отправка outbox; повторная доставка допустима."""

import asyncio
import logging
import socket
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import cache, partial
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from dishka import AsyncContainer, Provider, Scope, from_context, make_async_container, provide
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
from app.infra.listings import QuoteClients, build_direct_quote
from app.infra.models import QuoteOutbox
from app.infra.postgres import PostgresQuotes
from app.infra.redis_adapters import RedisCache, StreamQueue, trim_confirmed
from app.llm.vehicle_request import offer_client, photo_client
from app.providers.avito import AvitoProvider
from app.quotes.ports import Files, ListingProcessor
from app.quotes.service import QuoteService
from app.services.cover_cache import CoverCache

if __name__ == "__main__":
    configure_logging("quote_worker")

log = logging.getLogger("app.quote_worker")
consumer_group = "ast-quote-workers"


class WorkerSettings(RuntimeSettings):
    """Настройки очереди, читаемые при запуске воркера.

    :ivar storage_path: Каталог хранения документов.
    :ivar quote_worker_concurrency: Число одновременных заданий КП.
    :ivar quote_pending_idle_ms: Порог простоя задания в мс.
    """

    storage_path: Path = Path("/data/documents")
    quote_worker_concurrency: int = 1
    quote_pending_idle_ms: int = 300_000

    @property
    def concurrency(self) -> int:
        """Ограничивает число одновременных обработчиков диапазоном от одного до четырёх.

        :returns: Число одновременных операций.
        """
        return max(1, min(4, self.quote_worker_concurrency))


@dataclass(frozen=True)
class QuoteMessage:
    """Содержит идентификатор заявки и ожидаемую попытку обработки.

    :ivar quote_id: Идентификатор заявки на КП.
    :ivar attempt: Номер попытки обработки.
    """

    quote_id: UUID
    attempt: int

    @classmethod
    def from_payload(cls, body: Mapping[str, Any]) -> "QuoteMessage":
        """Разбирает сообщение очереди и отклоняет некорректные идентификатор и попытку.

        :param body: Содержимое сообщения.
        :returns: Задание из сообщения очереди.
        :raises InvalidInput: Некорректное сообщение очереди заявок.
        """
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
    """Публикует неотправленные задания outbox и фиксирует время публикации.

    :param container: Контейнер зависимостей процесса.
    :param queue: Очередь заданий.
    :returns: Число опубликованных заданий.
    """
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
                """Сохраняет порядок попыток одной заявки при независимой отправке остальных.

                :param quote_id: Идентификатор заявки на КП.
                :param numbers: Числа из исходного текста.
                """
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
    """Повторяет публикацию outbox с паузой после временного сбоя хранилища.

    :param container: Контейнер зависимостей процесса.
    :param queue: Очередь заданий.
    """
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
    """Раз в час измеряет размер потока и при заданном сроке удаляет подтверждённое.

    :param redis: Клиент Redis.
    :param runtime: Настройки запуска процесса.
    """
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
    """Пытается взять неблокирующую advisory-блокировку заявки на текущем соединении.

    :param session: Сессия базы данных для текущей операции.
    :param quote_id: Идентификатор заявки на КП.
    :returns: True, если блокировка получена.
    """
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
    """Снимает advisory-блокировку заявки, если она принадлежала этому соединению.

    :param session: Сессия базы данных для текущей операции.
    :param quote_id: Идентификатор заявки на КП.
    """
    await session.execute(
        select(
            func.pg_advisory_unlock(
                func.hashtextextended(f"quote:{quote_id}", 0),
            )
        )
    )


@dataclass
class QuoteWorker:
    """Обрабатывает доставки очереди в отдельной сессии и удерживает блокировку заявки.

    :ivar container: Контейнер зависимостей процесса.
    :ivar processor: Обработчик заявок.
    :ivar files: Хранилище документов.
    :ivar redis: Клиент Redis.
    :ivar group: Группа для обработки.
    :ivar limit: Ограничитель числа одновременных запросов.
    """

    container: AsyncContainer
    processor: ListingProcessor
    files: Files
    redis: Redis
    group: str = consumer_group
    limit: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(WorkerSettings().concurrency))

    async def handle(self, body: Mapping[str, Any], message: RedisMessage) -> None:
        """Обрабатывает одну доставку и подтверждает её только после фиксации результата.

        :param body: Содержимое сообщения.
        :param message: Сообщение потока Redis.
        """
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
    """Связывает обе подписки с воркером одного экземпляра FastStream.

    :ivar worker: Обработчик заданий.
    """

    worker: QuoteWorker | None = None


class WorkerProvider(Provider):
    """Создаёт общие адаптеры воркера и закрывает их при остановке.

    :cvar runtime: Настройки запуска процесса.
    """

    runtime = from_context(provides=WorkerSettings, scope=Scope.APP)

    @provide(scope=Scope.APP)
    async def redis(self, runtime: WorkerSettings) -> AsyncIterator[Redis]:
        """Открывает соединение очереди и закрывает его даже при сбое запуска воркера.

        :param runtime: Настройки запуска процесса.
        :yields: Клиент Redis на время работы.
        """
        client = Redis.from_url(runtime.queue_url)
        try:
            yield client
        finally:
            await client.aclose()

    @provide(scope=Scope.APP)
    async def result_cache(self, files: LocalFiles) -> AsyncIterator[FileCache]:
        """Запускает уборку кэша обложек и анализа на томе КП до остановки процесса.

        :param files: Хранилище документов.
        :yields: Кэш на время работы с хранилищем.
        """
        async with managed_cache(files.root / ".result-cache") as cache:
            yield cache

    @provide(scope=Scope.APP)
    def processor(
        self,
        runtime: WorkerSettings,
        cache: FileCache,
        redis: Redis,
        settings: Settings,
        clients: QuoteClients,
        pricing: OfferPricing,
        avito: AvitoProvider,
    ) -> ListingProcessor:
        """Собирает обработчик с отдельным кэшем оснащения на общем с почтой томе.

        :param runtime: Настройки запуска процесса.
        :param cache: Кэш повторно используемых результатов.
        :param redis: Клиент Redis.
        :param settings: Настройки приложения.
        :param clients: Клиенты обработки объявления и фотографий КП.
        :param pricing: Параметры наценки и НДС.
        :param avito: Клиент площадки Авито.
        :returns: Обработчик объявления.
        """
        return build_direct_quote(
            settings=settings,
            clients=clients,
            pricing=pricing,
            avito=avito,
            cover_cache=CoverCache(cache, legacy=RedisCache(redis)),
            analysis_cache=cache,
            reference_cache=FileCache(runtime.storage_path / ".result-cache"),
        )

    @provide(scope=Scope.APP)
    def clients(self, settings: Settings) -> QuoteClients:
        """Создаёт клиенты для независимых этапов обработки КП.

        :param settings: Настройки приложения.
        :returns: Клиенты создания КП.
        """
        return QuoteClients(offer_client(settings), photo_client(settings))

    @provide(scope=Scope.APP)
    async def avito(self, settings: Settings) -> AsyncIterator[AvitoProvider]:
        """Открывает браузер Авито по требованию и закрывает его при остановке воркера.

        :param settings: Настройки приложения.
        :yields: Клиент Авито на время работы.
        """
        provider = AvitoProvider(settings)
        try:
            yield provider
        finally:
            await provider.aclose()


@asynccontextmanager
async def lifespan(
    runtime: WorkerSettings,
    broker: RedisBroker,
    state: _ApplicationState,
) -> AsyncIterator[None]:
    """Создаёт общие ресурсы воркера и освобождает их при остановке.

    :param runtime: Настройки запуска процесса.
    :param broker: Брокер сообщений.
    :param state: Текущее состояние операции.
    :yields: Управление на время действия контекста.
    """
    async with make_async_container(
        ApplicationProvider(),
        WorkerProvider(),
        context={WorkerSettings: runtime},
    ) as container:
        queue = StreamQueue(broker, runtime.queue_stream)
        redis = await container.get(Redis)
        try:
            await redis.xgroup_create(runtime.queue_stream, consumer_group, id="0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise
        state.worker = QuoteWorker(
            container=container,
            processor=await container.get(ListingProcessor),
            files=await container.get(Files),
            redis=redis,
            limit=asyncio.Semaphore(runtime.concurrency),
        )
        tasks = [
            asyncio.create_task(publish_outbox_forever(container, queue)),
            asyncio.create_task(maintain_queue(redis, runtime)),
        ]
        try:
            yield
        finally:
            try:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                state.worker = None


def create_app() -> FastStream:
    """Создаёт приложение и обе подписки с настройками очереди из текущего окружения.

    :returns: Приложение обработчика очереди.
    """
    runtime = WorkerSettings()
    consumer = f"{socket.gethostname()}-{uuid4().hex}"
    broker = RedisBroker(runtime.queue_url, logger=logging.getLogger("faststream.ast.redis"))
    state = _ApplicationState()

    async def handle_quote(body: dict[str, Any], message: RedisMessage) -> None:
        """Передаёт доставку только воркеру, которому принадлежат подписки.

        :param body: Содержимое сообщения.
        :param message: Сообщение потока Redis.
        :raises RuntimeError: Воркер заявок не инициализирован.
        """
        if state.worker is None:
            raise RuntimeError("Воркер заявок не инициализирован")
        await state.worker.handle(body, message)

    application = FastStream(broker, lifespan=partial(lifespan, runtime, broker, state), logger=log)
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
    """Сохраняет единственный экземпляр для прежней точки входа FastStream.

    :returns: Приложение обработчика очереди.
    """
    return create_app()


def __getattr__(name: str) -> FastStream:
    """Поддерживает импорт app без создания подписок при загрузке модуля.

    :param name: Имя для поиска или отображения.
    :returns: Приложение обработчика очереди.
    :raises AttributeError: Имя атрибута не поддерживается.
    """
    if name == "app":
        return _default_app()
    raise AttributeError(name)


if __name__ == "__main__":
    asyncio.run(create_app().run())
