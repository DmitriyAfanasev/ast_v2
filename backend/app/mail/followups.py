"""Сценарий отправки напоминаний после полной сверки входящих."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from app.domain.followups import SAMARA, FollowupCandidate, FollowupIssue, reminder_text
from app.mail.ports import FollowupMailbox, FollowupRepository, PreparedFollowup, SubmissionFailure

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class FollowupSender:
    """Сопровождает открытые заявки после отправки КП и сверки входящих.

    :ivar repository: Репозиторий данных сценария.
    :ivar mailbox: Почтовый ящик для операции.
    """

    repository: FollowupRepository
    mailbox: FollowupMailbox

    async def run(self, now: datetime | None = None) -> None:
        """Обрабатывает окно 17:00 по Самаре. Явное время фиксирует часы на весь проход.

        :param now: Момент, относительно которого выполняется проверка.
        """
        current = (now or datetime.now(UTC)).astimezone(SAMARA)
        if current.hour == 9:
            await self.repository.prepare_calls(current)
            return
        if current.hour != 17:
            return

        for item in await self.repository.candidates(current):
            if item.thread.first_id is not None:
                continue
            prepared = await self._prepare(item)
            if isinstance(prepared, FollowupIssue):
                await self.repository.record_issue(item, prepared, current)
                log.warning("Пропуск касания UID %s: %s", item.thread.uid, prepared)
                if prepared == FollowupIssue.IMAP:
                    return
                continue

            attempt = now or datetime.now(UTC)
            if attempt.astimezone(SAMARA).hour != 17:
                return
            if not await self.repository.reserve(item, prepared.message_id, attempt):
                continue
            match await prepared.submit():
                case SubmissionFailure.NOT_SUBMITTED:
                    await self.repository.release(item.thread, prepared.message_id)
                    log.warning("SMTP недоступен до передачи касания UID %s", item.thread.uid)
                    return
                case SubmissionFailure.UNKNOWN:
                    continue
                case bytes() as raw:
                    await self._confirm(item, prepared.message_id, now or datetime.now(UTC), raw)

    async def _prepare(self, item: FollowupCandidate) -> PreparedFollowup | FollowupIssue:
        """Останавливает ошибочное КП до проверки почты.

        :param item: Элемент текущей выборки.
        :returns: Подготовленное письмо или причина отказа.
        """
        if item.mismatch:
            return FollowupIssue.MISMATCH
        if not item.thread.recipient:
            return FollowupIssue.MANAGER
        text = reminder_text(item.vehicle, item.sent)
        return await self.mailbox.prepare(item, text)

    async def _confirm(
        self,
        item: FollowupCandidate,
        message_id: str,
        sent_at: datetime,
        raw: bytes,
    ) -> None:
        """Отмечает успех в журнале только после фиксации касания и копии письма.

        :param item: Элемент текущей выборки.
        :param message_id: Идентификатор сообщения.
        :param sent_at: Момент отправки письма.
        :param raw: Данные до разбора.
        """
        thread = item.thread
        await self.repository.confirm(thread, message_id, sent_at, raw)
        log.info("Единственное напоминание по UID %s отправлено", thread.uid)
