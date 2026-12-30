import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from app.core.config import Settings
from app.domain.errors import StateConflict
from app.mail import worker
from app.mail.store import ClaimedMail, MailStore, OutgoingMail
from app.services.mailbox import (
    Mailbox,
    MailSettings,
)
from app.services.offer_workflow import PreparedOffer
from sqlalchemy.ext.asyncio import AsyncSession
from support.mail import VALIDITY, incoming


@pytest.mark.parametrize("missing", [False, True])
def test_imap_batch_preserves_uid_order_and_stops_before_gap(
    monkeypatch: pytest.MonkeyPatch,
    missing: bool,
) -> None:
    """Обратный порядок ответов и пропуск UID не сдвигают курсор за недоставленное письмо."""
    client = MagicMock()
    client.select.return_value = ("OK", [])
    client.response.return_value = ("UIDVALIDITY", [b"7"])
    parts = []
    for uid in (15, 13, 11):
        if missing and uid == 13:
            continue
        raw = f"From: a@example.org\r\nMessage-ID: <{uid}@example.org>\r\n\r\n{uid}".encode()
        parts.extend([(b"1 (BODY[] {50}", raw), f" UID {uid})".encode()])
    client.uid.side_effect = [
        ("OK", [b"11 13 15"]),
        ("OK", [f"1 (UID {uid} RFC822.SIZE 50)".encode() for uid in (11, 13, 15)]),
        ("OK", parts),
    ]
    connection = MagicMock()
    connection.__enter__.return_value = client
    monkeypatch.setattr("app.services.mailbox.imaplib.IMAP4_SSL", lambda *a, **k: connection)
    generation, messages = Mailbox(MailSettings("office@example.org", "test")).read_after(10)
    assert generation == 7
    expected = [11] if missing else [11, 13, 15]
    assert [(item.uid, item.text) for item in messages] == [(uid, str(uid)) for uid in expected]


@pytest.mark.usefixtures("single_mail_request")
async def test_imap_outage_prepares_saved_request_but_defers_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Готовит КП при тайм-ауте и отправляет его только после сверки исходного ящика."""
    claim = ClaimedMail(incoming(11), VALIDITY, uuid4(), confirmed_request=True)
    store = Mock(spec=MailStore)
    store.session = AsyncMock(spec=AsyncSession)
    store.mailbox = "office@example.org"
    monkeypatch.setattr(worker, "send_feedback", AsyncMock())
    store.cursor.return_value = (VALIDITY, 11)
    store.claim_message.side_effect = [claim, None, None]
    store.pending_flags.return_value = []
    store.pending_copies.return_value = []
    mailbox = Mock(spec=Mailbox)
    mailbox.read_after.side_effect = [TimeoutError(), (VALIDITY + 1, []), (VALIDITY, [])]
    mailbox.build_reply = Mailbox(MailSettings("office@example.org", "test")).build_reply
    processing = worker.MailProcessing(
        Settings(_env_file=None), worker.OfferPricing(), AsyncMock(),
    )
    monkeypatch.setattr(
        "app.mail.scenarios.search.prepare_offer", AsyncMock(return_value=PreparedOffer(b"PDF", None)),
    )

    @asynccontextmanager
    async def open_store() -> AsyncIterator[MailStore]:
        """Выдаёт очередь с одним уже принятым письмом."""
        yield store

    store.due_outgoing.side_effect = [[{"message_id": claim.message.message_id}], []]
    delay = await worker.poll_with_retry_delay(
        store, mailbox, processing, 0, 60, open_store, 1,
    )
    assert delay == (1, 30)
    assert store.queue_reply.await_args.args[3] == b"PDF"
    store.due_outgoing.assert_not_awaited()
    store.ingest.assert_not_awaited()
    with pytest.raises(StateConflict, match="UIDVALIDITY"):
        await worker.poll(store, mailbox, processing, open_store, 1)
    mailbox.send_prepared.assert_not_called()
    store.claim_outgoing.return_value = OutgoingMail(
        claim.message.message_id, 11, VALIDITY, store.queue_reply.await_args.args[1], 0, False, False,
    )
    await worker.poll(store, mailbox, processing, open_store, 1)
    mailbox.send_prepared.assert_called_once()
    store.queue_reply.assert_awaited_once()


async def test_imap_failure_during_search_keeps_active_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сбой первого FETCH не прерывает поиск, следующий опрос и повтор флагов."""
    store = AsyncMock(spec=MailStore)
    store.session = AsyncMock(spec=AsyncSession)
    store.mailbox = "office@example.org"
    monkeypatch.setattr(worker, "send_feedback", AsyncMock())
    store.claim_message.side_effect = [ClaimedMail(incoming(1), VALIDITY, uuid4()), None]
    store.cursor.return_value = (VALIDITY, 1)
    store.due_outgoing.return_value = []
    store.pending_copies.return_value = []
    store.pending_flags.return_value = [{"uid": 1}]
    received, marked = asyncio.Event(), asyncio.Event()
    client = MagicMock()
    client.select.return_value = ("OK", [])
    client.response.return_value = ("UIDVALIDITY", [str(VALIDITY).encode()])
    client.uid.side_effect = [
        ("OK", [b"2"]), ("NO", []), ("OK", [b""]),
        *[("OK", [b""])] * 20,
    ]
    connection = MagicMock()
    connection.__enter__.return_value = client
    monkeypatch.setattr("app.services.mailbox.imaplib.IMAP4_SSL", lambda *a, **k: connection)
    mailbox = Mailbox(MailSettings("office@example.org", "test"))

    @asynccontextmanager
    async def open_store():
        """Выдаёт контролируемое хранилище без обращения к рабочему ящику."""
        yield store

    async def finish(*args: object) -> None:
        """Удерживает поиск до следующего успешного опроса и повторной отметки."""
        await received.wait()
        await marked.wait()

    async def mark(*args: object) -> bool:
        """Подтверждает повтор установки флага, пока поиск ещё занят."""
        marked.set()
        return True

    store.ingest.side_effect = lambda *args: received.set()
    monkeypatch.setattr(worker, "process_message", finish)
    monkeypatch.setattr(worker, "mark_processed_read", mark)
    settings = Settings(_env_file=None).model_copy(update={"mail_poll_interval_seconds": 0.05})
    processing = worker.MailProcessing(
        settings, worker.OfferPricing(), AsyncMock(),
    )
    async with asyncio.timeout(4):
        await worker.process_pending(store, mailbox, VALIDITY, processing, open_store, 1)
    assert received.is_set() and marked.is_set()
    assert all(call.args == (VALIDITY, []) for call in store.ingest.await_args_list)
