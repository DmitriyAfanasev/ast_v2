"""Раздельные адаптеры очереди и необязательного кеша."""

from uuid import UUID

from faststream.redis import RedisBroker
from redis.asyncio import Redis
from redis.exceptions import RedisError


class StreamQueue:
    def __init__(self, broker: RedisBroker, stream: str):
        self.broker, self.stream = broker, stream

    async def publish(self, quote_id: UUID, attempt: int):
        await self.broker.publish(
            {"quote_id": str(quote_id), "attempt": attempt}, stream=self.stream
        )


class RedisCache:
    def __init__(self, client: Redis, prefix: str = "ast:cache:"):
        self.client, self.prefix = client, prefix

    async def get(self, key: str) -> bytes | None:
        try:
            return await self.client.get(self.prefix + key)
        except RedisError:
            return None

    async def set(self, key: str, value: bytes, ttl: int):
        try:
            await self.client.set(self.prefix + key, value, ex=ttl)
        except RedisError:
            return
