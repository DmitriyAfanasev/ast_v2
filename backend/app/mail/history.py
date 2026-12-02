"""Чтение почтовых заявок и статистики за локальный календарный день."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def day_bounds(day: date | None, timezone: str):
    try:
        zone = ZoneInfo(timezone)
        if day is None:
            return None, None
        start = datetime.combine(day, time.min, tzinfo=zone).astimezone(UTC)
        end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone).astimezone(UTC)
        return start, end
    except (ValueError, OverflowError, ZoneInfoNotFoundError) as error:
        raise ValueError("Некорректная дата или часовой пояс") from error


async def history(
    pool, mailbox: str, day: date | None, timezone: str, limit: int, before: str | None
):
    start, end = day_bounds(day, timezone)
    mailbox = mailbox.strip().casefold()
    if not mailbox:
        raise ValueError("Почтовый ящик не настроен")
    where = """m.mailbox=$1 AND m.category IS DISTINCT FROM 'other'
        AND ($2::timestamptz IS NULL OR (m.received_at >= $2 AND m.received_at < $3))"""
    async with pool.acquire() as c:
        stats = await c.fetchrow(
            f"""SELECT COUNT(*) AS total,
            COUNT(*) FILTER (WHERE m.category='request') AS requests,
            COUNT(*) FILTER (WHERE m.category='request' AND m.status='sent') AS sent,
            COUNT(*) FILTER (WHERE m.status IN ('failed_or_delivery_unknown','invalid_message','classification_uncertain') OR p.state='unknown') AS needs_attention
            FROM mail_messages m LEFT JOIN mail_pending_outgoing p
              ON p.mailbox=m.mailbox AND p.message_id=m.message_id
            WHERE {where}""",
            mailbox,
            start,
            end,
        )
        rows = await c.fetch(
            f"""SELECT m.message_id,m.uid,m.status,m.category,m.sender,m.subject,
            m.request_text,m.response_text,m.response_has_pdf,m.received_at,m.received_at_source,m.sent_at,
            p.state AS outgoing_state
            FROM mail_messages m LEFT JOIN mail_pending_outgoing p
              ON p.mailbox=m.mailbox AND p.message_id=m.message_id
            WHERE {where} AND ($4::text IS NULL OR
              (COALESCE(m.received_at,'-infinity'::timestamptz),m.uid,m.message_id) <
              (SELECT COALESCE(anchor.received_at,'-infinity'::timestamptz),anchor.uid,anchor.message_id
               FROM mail_messages anchor WHERE anchor.mailbox=$1 AND anchor.message_id=$4))
            ORDER BY COALESCE(m.received_at,'-infinity'::timestamptz) DESC,m.uid DESC,m.message_id DESC
            LIMIT $5""",
            mailbox,
            start,
            end,
            before,
            limit + 1,
        )
    has_more = len(rows) > limit
    page = rows[:limit]
    return {
        **dict(stats),
        "items": [dict(row) for row in page],
        "next_cursor": page[-1]["message_id"] if has_more else None,
    }
