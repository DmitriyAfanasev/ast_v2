"""Раздельные адаптеры очереди и необязательного кеша."""

from uuid import UUID

from faststream.redis import RedisBroker
from redis.asyncio import Redis
from redis.exceptions import RedisError, WatchError


class StreamQueue:
    """Публикует задания заявок в Redis Streams."""

    def __init__(self, broker: RedisBroker, stream: str) -> None:
        """Принимает брокер и имя потока."""
        self.broker, self.stream = broker, stream

    async def publish(self, quote_id: UUID, attempt: int) -> None:
        """Публикует идентификатор заявки и номер попытки."""
        await self.broker.publish(
            {"quote_id": str(quote_id), "attempt": attempt}, stream=self.stream
        )


class RedisCache:
    """Читает и пишет необязательный кеш с префиксом пространства имён."""

    def __init__(self, client: Redis, prefix: str = "ast:cache:") -> None:
        """Принимает клиент Redis и префикс ключей."""
        self.client, self.prefix = client, prefix

    async def get(self, key: str) -> bytes | None:
        """Читает значение и скрывает временные ошибки Redis."""
        try:
            return await self.client.get(self.prefix + key)
        except RedisError:
            return None

    async def set(
        self,
        key: str,
        value: bytes,
        ttl: int,
    ) -> None:
        """Пишет значение с TTL и скрывает временные ошибки Redis."""
        try:
            await self.client.set(self.prefix + key, value, ex=ttl)
        except RedisError:
            return


def _stream_millis(value: bytes | str) -> int:
    """Извлекает миллисекунды из ID потока для обоих режимов декодирования Redis."""
    text = value.decode("ascii") if isinstance(value, bytes) else value
    return int(text.partition("-")[0])


async def trim_confirmed(redis: Redis, stream: str, days: int) -> int:
    """Сокращает старую часть потока до первой неподтверждённой доставки любой группы.

    Сохраняет всю миллисекунду пограничной записи. При изменении потока или групп
    между чтением и удалением пропускает проход. Нулевой срок отключает очистку.
    """
    if days <= 0:
        return 0
    seconds, _ = await redis.time()
    cutoff = (seconds - days * 86_400) * 1000
    async with redis.pipeline() as transaction:
        await transaction.watch(stream)
        groups = await redis.xinfo_groups(stream)
        if not groups:
            return 0
        for group in groups:
            delivered = group["last-delivered-id"]
            cutoff = min(cutoff, _stream_millis(delivered))
            if group["pending"]:
                pending = await redis.xpending(stream, group["name"])
                if not pending["min"]:
                    return 0
                cutoff = min(cutoff, _stream_millis(pending["min"]))
        if cutoff <= 0:
            return 0
        transaction.multi()
        transaction.xtrim(stream, minid=f"{cutoff}-0", approximate=True, limit=1000)
        try:
            (removed,) = await transaction.execute()
        except WatchError:
            return 0
        return int(removed)
