
import pytest
from app.mail.worker import poll_with_retry_delay

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


@pytest.mark.asyncio
async def test_transient_poll_failure_retries_then_resets(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    async def fake_poll(*args: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise OSError("TLS interrupted")

    monkeypatch.setattr("app.mail.worker.poll", fake_poll)
    assert await poll_with_retry_delay(None, None, None, 0, 60, None, 1) == (1, 30)
    assert await poll_with_retry_delay(None, None, None, 1, 60, None, 1) == (2, 60)
    assert await poll_with_retry_delay(None, None, None, 2, 60, None, 1) == (0, 60)
    assert await poll_with_retry_delay(None, None, None, 0, 45, None, 1) == (0, 45)
