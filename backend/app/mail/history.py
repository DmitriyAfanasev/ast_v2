"""Чтение почтовых заявок и статистики за локальный календарный день."""

from datetime import UTC, date, datetime, time, timedelta
from typing import cast as type_cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import DateTime, and_, cast, func, literal, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.domain.errors import InvalidInput
from app.infra.models import MailMessage, MailPendingOutgoing
from app.mail.models import NO_OFFER_STATUS, MailHistoryEntry, MailHistoryPage
from app.mail.notifications import LOGIN_CODE_SUBJECT, NO_REPLY_SENDER


def day_bounds(day: date | None, timezone: str) -> tuple[datetime | None, datetime | None]:
    """Вычисляет полуоткрытый интервал локального дня в UTC."""

    try:
        zone = ZoneInfo(timezone)
        if day is None:
            return None, None
        start = datetime.combine(day, time.min, tzinfo=zone).astimezone(UTC)
        end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone).astimezone(UTC)
        return start, end
    except (ValueError, OverflowError, ZoneInfoNotFoundError) as error:
        raise InvalidInput("Некорректная дата или часовой пояс") from error


async def history(
    session: AsyncSession,
    mailbox: str,
    day: date | None,
    timezone: str,
    limit: int,
    before: str | None,
) -> MailHistoryPage:
    """Читает страницу и счётчики заявок в текущей транзакции."""
    start, end = day_bounds(day, timezone)
    mailbox = mailbox.strip().casefold()
    if not mailbox:
        raise InvalidInput("Почтовый ящик не настроен")
    m, p = MailMessage, MailPendingOutgoing
    login_notification = and_(
        m.sender.regexp_match(NO_REPLY_SENDER),
        m.subject.regexp_match(LOGIN_CODE_SUBJECT),
    )
    criteria = [
        m.mailbox == mailbox,
        m.category.is_distinct_from("other"),
        m.incoming_automated.is_not(True),
        login_notification.is_not(True),
    ]
    if start is not None:
        criteria.extend((m.received_at >= start, m.received_at < end))
    join = and_(p.mailbox == m.mailbox, p.message_id == m.message_id)
    stats_query = (
        select(
            func.count().label("total"),
            func.count().filter(m.category == "request").label("requests"),
            func.count().filter(m.category == "request", m.status == "sent").label("sent"),
            func.count()
            .filter(
                or_(
                    m.status.in_(
                        [
                            "failed_or_delivery_unknown",
                            "invalid_message",
                            "classification_uncertain",
                            NO_OFFER_STATUS,
                        ]
                    ),
                    p.state == "unknown",
                )
            )
            .label("needs_attention"),
        )
        .select_from(m)
        .outerjoin(p, join)
        .where(*criteria)
    )
    minus_infinity = cast(literal("-infinity"), DateTime(timezone=True))
    received = func.coalesce(m.received_at, minus_infinity)
    keys = select(m.message_id, m.received_at, m.uid).where(*criteria)
    dated_keys = keys.where(m.received_at.is_not(None))
    undated_keys = keys.where(m.received_at.is_(None))
    if before is not None:
        anchor = aliased(MailMessage)
        cursor = (
            select(func.coalesce(anchor.received_at, minus_infinity), anchor.uid, anchor.message_id)
            .where(anchor.mailbox == mailbox, anchor.message_id == before)
            .scalar_subquery()
        )
        # На датированных строках сравниваем непосредственно поля индекса.
        dated_keys = dated_keys.where(tuple_(m.received_at, m.uid, m.message_id) < cursor)
        undated_keys = undated_keys.where(tuple_(minus_infinity, m.uid, m.message_id) < cursor)
    # Сортируем две короткие страницы по индексу (mailbox, received_at DESC, uid DESC).
    # Обычный DESC ставит NULL первыми, а в истории они идут после датированных писем.
    order = (m.uid.desc(), m.message_id.desc())
    dated = dated_keys.order_by(m.received_at.desc(), *order).limit(limit + 1)
    if start is None:
        undated = undated_keys.order_by(*order).limit(limit + 1)
        candidates = dated.union_all(undated).subquery()
    else:
        candidates = dated.subquery()
    query = (
        select(
            m.message_id,
            m.uid,
            m.status,
            m.processing_error,
            m.processing_stage,
            m.search_providers,
            m.processing_started_at,
            m.processing_finished_at,
            m.search_started_at,
            m.search_finished_at,
            m.category,
            m.sender,
            m.subject,
            m.request_text,
            m.response_text,
            m.response_has_pdf,
            m.listing_url,
            m.received_at,
            m.received_at_source,
            m.sent_at,
            p.state.label("outgoing_state"),
        )
        .join(candidates, candidates.c.message_id == m.message_id)
        .outerjoin(p, join)
        .where(m.mailbox == mailbox)
        .order_by(received.desc(), *order)
        .limit(limit + 1)
    )
    stats = (await session.execute(stats_query)).mappings().one()
    rows = (await session.execute(query)).mappings().all()
    has_more = len(rows) > limit
    page = rows[:limit]
    return {
        "total": stats["total"],
        "requests": stats["requests"],
        "sent": stats["sent"],
        "needs_attention": stats["needs_attention"],
        "items": [type_cast(MailHistoryEntry, dict(row)) for row in page],
        "next_cursor": page[-1]["message_id"] if has_more else None,
    }


class PostgresMailHistory:
    """Читает историю почтового ящика и вложения из PostgreSQL."""

    def __init__(self, session: AsyncSession, mailbox: str) -> None:
        """Принимает область чтения и сессию запроса."""
        self.session = session
        self.mailbox = mailbox.strip().casefold()

    async def page(
        self,
        day: date | None,
        timezone: str,
        limit: int,
        before: str | None,
    ) -> MailHistoryPage:
        """Читает историю в порядке от новых сообщений к старым."""
        return await history(self.session, self.mailbox, day, timezone, limit, before)

    async def attachment(self, message_id: str) -> bytes | None:
        """Возвращает PDF только для почтовой заявки в настроенном ящике."""
        content = await self.session.scalar(
            select(MailMessage.response_pdf).where(
                MailMessage.mailbox == self.mailbox,
                MailMessage.message_id == message_id,
                MailMessage.category == "request",
            )
        )
        return bytes(content) if content is not None else None
