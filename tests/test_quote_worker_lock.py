from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from app import quote_worker
from app.domain.errors import InvalidInput


@pytest.mark.asyncio
async def test_busy_quote_does_not_consume_a_slot_or_ack(monkeypatch):
    session = AsyncMock()
    session.scalar.return_value = False
    message = AsyncMock()

    @asynccontextmanager
    async def scope():
        container = AsyncMock()
        container.get.return_value = session
        yield container

    worker = quote_worker.QuoteWorker(
        container=scope,
        processor=AsyncMock(),
        files=AsyncMock(),
        queue=AsyncMock(),
        redis=AsyncMock(),
    )
    monkeypatch.setattr(quote_worker.state, "worker", worker)
    await quote_worker.handle_quote({"quote_id": str(uuid4()), "attempt": 1}, message)

    session.scalar.assert_awaited_once()
    session.execute.assert_not_awaited()
    message.ack.assert_not_awaited()
    assert not worker.limit.locked()


@pytest.mark.asyncio
async def test_malformed_quote_message_is_rejected():
    payload = {"quote_id": "not-a-uuid", "attempt": 1}

    with pytest.raises(InvalidInput, match="Некорректное сообщение очереди заявок"):
        quote_worker.QuoteMessage.from_payload(payload)
