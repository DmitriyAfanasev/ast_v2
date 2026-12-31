from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from app import quote_worker
from app.domain.errors import InvalidInput


@pytest.mark.asyncio
async def test_busy_quote_does_not_consume_a_slot_or_ack() -> None:
    """Занятая заявка остаётся без ACK и освобождает слот для других доставок."""
    session = AsyncMock()
    session.scalar.return_value = False
    message = AsyncMock()

    @asynccontextmanager
    async def scope() -> AsyncIterator[AsyncMock]:
        """Предоставляет сессию с занятой блокировкой."""
        container = AsyncMock()
        container.get.return_value = session
        yield container

    worker = quote_worker.QuoteWorker(
        container=scope,
        processor=AsyncMock(),
        files=AsyncMock(),
        redis=AsyncMock(),
    )
    await worker.handle({"quote_id": str(uuid4()), "attempt": 1}, message)

    session.scalar.assert_awaited_once()
    session.execute.assert_not_awaited()
    message.ack.assert_not_awaited()
    assert not worker.limit.locked()


@pytest.mark.asyncio
async def test_malformed_quote_message_is_rejected():
    payload = {"quote_id": "not-a-uuid", "attempt": 1}

    with pytest.raises(InvalidInput, match="Некорректное сообщение очереди заявок"):
        quote_worker.QuoteMessage.from_payload(payload)
