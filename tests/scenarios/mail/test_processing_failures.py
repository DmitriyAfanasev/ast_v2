"""Различия между отказом уведомления и потерей подтверждения записи в БД."""

from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from app.core.config import Settings
from app.infra.container import ApplicationProvider
from app.infra.telegram import TelegramBot, TelegramUnavailable
from app.mail.messages import ClaimedMail
from app.mail.processing_ports import ProcessingStore
from app.mail.worker import MailProcessing, MailWorkerProvider, process_message
from app.services.mailbox import Mailbox
from dishka import make_async_container
from pydantic import SecretStr
from sqlalchemy.exc import SQLAlchemyError
from support.mail import VALIDITY, incoming


@pytest.mark.usefixtures("single_mail_request")
@pytest.mark.parametrize("failure", ["storage", "notification", "same_topic"])
async def test_manual_search_failure_boundary(
    failure: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сбой записи требует восстановления, недоступность уведомления оставляет итог поиска."""
    settings = Settings(
        _env_file=None,
        storage_path=str(tmp_path),
        telegram_bot_token=SecretStr("fake"),
        telegram_manual_search_chat_id="https://t.me/test_team/7/13",
        telegram_reports_chat_id="https://t.me/test_team/7" if failure == "same_topic" else "-123",
    )
    monkeypatch.setattr("app.infra.container.get_settings", lambda: settings)
    monkeypatch.setenv("QUOTE_DATABASE_URL", "postgresql://localhost/test")
    notifications: list[str] = []

    async def unavailable(bot: TelegramBot, chat_id: str, text: str) -> None:
        """Фиксирует попытку отправки без сетевого доступа."""
        notifications.append(chat_id)
        raise TelegramUnavailable

    monkeypatch.setattr(TelegramBot, "send", unavailable)
    search = AsyncMock(return_value=None)
    if failure == "storage":
        search.side_effect = SQLAlchemyError("Потеряно подтверждение записи прогресса")
    monkeypatch.setattr("app.mail.scenarios.search.prepare_offer", search)
    store = Mock(spec=ProcessingStore)
    claim = ClaimedMail(incoming(1), VALIDITY, uuid4(), confirmed_request=True)
    async with make_async_container(ApplicationProvider(), MailWorkerProvider()) as container:
        processing = replace(await container.get(MailProcessing), seller_exclusions=None)
        if failure == "storage":
            with pytest.raises(SQLAlchemyError):
                await process_message(store, Mock(spec=Mailbox), claim, processing)
            store.finish_message.assert_not_awaited()
        else:
            await process_message(store, Mock(spec=Mailbox), claim, processing)
            assert store.finish_message.await_args.args[1] == "no_offer"
    assert notifications == (
        [settings.telegram_manual_search_chat_id] if failure == "notification" else []
    )
