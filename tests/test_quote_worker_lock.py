from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from app import quote_worker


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

    monkeypatch.setitem(quote_worker.state, "container", scope)
    await quote_worker.handle_quote({"quote_id": str(uuid4()), "attempt": 1}, message)

    session.scalar.assert_awaited_once()
    session.execute.assert_not_awaited()
    message.ack.assert_not_awaited()
    assert not quote_worker.processing_limit.locked()
