"""Повторное использование проверенной обложки по содержимому исходного снимка."""

from hashlib import sha256

from app.quotes.ports import Cache


class CoverCache:
    """Хранит только проверенные JPEG, ограничивая срок и размер одной записи."""

    TTL_SECONDS = 24 * 60 * 60
    MAX_BYTES = 1_000_000

    def __init__(self, cache: Cache, *, legacy: Cache | None = None) -> None:
        """Принимает необязательное для работы очереди хранилище."""
        self.cache = cache
        self.legacy = legacy

    def key(self, original: bytes) -> str:
        """Разделяет версии правил ретуши и разные снимки даже при одинаковом URL."""
        return "front-cover:v1:" + sha256(original).hexdigest()

    async def get(self, original: bytes) -> bytes | None:
        """Отбрасывает повреждённую запись или обложку от другого исходника."""
        key = self.key(original)
        entry = await self.cache.get(key)
        if not entry and self.legacy is not None:
            entry = await self.legacy.get(key)
        if not entry:
            return None
        checksum, photo = entry[:32], entry[32:]
        if checksum != sha256(key.encode() + photo).digest():
            return None
        return photo

    async def save(self, original: bytes, verified: bytes) -> None:
        """Сохраняет результат после сверки автомобиля, ракурса, надписей и номера."""
        if not verified or len(verified) > self.MAX_BYTES:
            return
        key = self.key(original)
        checksum = sha256(key.encode() + verified).digest()
        await self.cache.set(key, checksum + verified, self.TTL_SECONDS)
