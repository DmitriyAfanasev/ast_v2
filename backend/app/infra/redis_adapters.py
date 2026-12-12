"""Раздельные адаптеры очереди и необязательного кеша."""

from uuid import UUID

from faststream.redis import RedisBroker
from redis.asyncio import Redis
from redis.exceptions import RedisError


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
