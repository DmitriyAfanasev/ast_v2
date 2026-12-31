"""Чтение статуса под сообщением с КП из той же проекции, что и карточка письма."""

from dataclasses import dataclass
from datetime import datetime, time

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.calls import WorkHours
from app.domain.followups import SAMARA, FollowupPolicy
from app.infra.followup_history import followup_details, followup_rows
from app.infra.models import MailFeedback, MailMessage
from app.mail.telegram_followup import OfferProgress


@dataclass(frozen=True)
class TelegramOfferState:
    """Связывает статус с сообщением в группе и текущим ответственным.

    :ivar message_id: Номер сообщения Telegram, если известен.
    :ivar owner: Владелец записи.
    :ivar assigned_at: Момент назначения ответственного.
    :ivar progress: Состояние выполнения.
    """

    message_id: int | None
    owner: str | None
    assigned_at: datetime | None
    progress: OfferProgress


@dataclass(frozen=True)
class TelegramOfferHistory:
    """Ограничивает чтение ящиком, чатом и режимом сопровождения.

    :ivar mailbox: Почтовый ящик для операции.
    :ivar chat: Адрес чата уведомлений.
    :ivar policy: Правила повторных обращений.
    :ivar hours: Рабочий календарь.
    """

    mailbox: str
    chat: str
    policy: FollowupPolicy
    hours: WorkHours

    async def read(
        self,
        session: AsyncSession,
        *,
        request_id: str | None = None,
        message_id: int | None = None,
    ) -> list[TelegramOfferState]:
        """При публикации читает заявку до присвоения Telegram ID, при сверке только отправленные.

        :param session: Сессия базы данных для текущей операции.
        :param request_id: Идентификатор запроса.
        :param message_id: Номер сообщения Telegram, если известен.
        :returns: Состояния предложений из истории переписки.
        """
        if not self.policy.since or not self.policy.enabled(self.mailbox):
            return []
        rows = followup_rows(self.mailbox, self.policy)
        m, f = MailMessage, MailFeedback
        query = (
            select(
                *rows.c, m.uid, m.sent_at, f.telegram_message_id, f.assignee_name, f.assigned_at,
            )
            .select_from(rows)
            .join(f, (f.mailbox == self.mailbox) & (f.request_id == rows.c.request_id))
            .join(m, (m.mailbox == f.mailbox) & (m.message_id == f.request_id))
            .where(
                f.call_chat == self.chat,
                rows.c.followup_status.is_not(None),
                m.sent_at >= datetime.combine(self.policy.since, time.min, SAMARA),
            )
            .order_by(m.sent_at.desc(), m.uid.desc())
        )
        if self.policy.control:
            query = query.where(func.lower(m.sender) == self.policy.control)
        if request_id is not None:
            query = query.where(f.request_id == request_id)
        else:
            query = query.where(f.telegram_message_id.is_not(None))
        if message_id is not None:
            query = query.where(f.telegram_message_id == message_id)
        states = []
        for row in (await session.execute(query)).mappings():
            if history := followup_details(row, self.hours):
                states.append(
                    TelegramOfferState(
                        row["telegram_message_id"],
                        row["assignee_name"],
                        row["assigned_at"],
                        OfferProgress(row["uid"], row["sent_at"], history),
                    ),
                )
        return states
