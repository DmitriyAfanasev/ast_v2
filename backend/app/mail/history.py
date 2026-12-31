"""Чтение почтовых заявок и статистики за выбранный период."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import cast as type_cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import DateTime, Text, and_, cast, func, literal, or_, select, tuple_
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql import ColumnElement, Select, Subquery

from app.domain.calls import WorkHours
from app.domain.errors import InvalidInput
from app.domain.followups import FollowupPolicy
from app.domain.mail_thread import EmailSearchRequest
from app.domain.offer_calculation import OfferCalculation, VatStatus
from app.infra.followup_history import followup_details, followup_rows, matches_followup
from app.infra.models import MailMessage, MailPendingOutgoing
from app.mail.models import (
    NO_OFFER_STATUS,
    FollowupFilter,
    MailHistoryEntry,
    MailHistoryPage,
    MailHistoryStatus,
)
from app.mail.notifications import LOGIN_CODE_SUBJECT, NO_REPLY_SENDER
from app.mail.review import OfferBatch, review_groups
from app.mail.search_parameters import saved_searches
from app.offers.progress import OfferComparison


def day_bounds(
    day: date | None,
    timezone: str,
    day_to: date | None = None,
) -> tuple[datetime | None, datetime | None]:
    """Вычисляет полуоткрытый интервал в UTC для локальных дат включительно.

    :param day: Календарная дата.
    :param timezone: Часовой пояс расчёта.
    :param day_to: Последняя дата периода.
    :returns: Начало и конец периода без отсутствующих ограничений.
    :raises InvalidInput: Входные данные не прошли проверку.
    """

    if day_to is not None and (day is None or day_to < day):
        raise InvalidInput("Укажите начало периода не позднее даты окончания")
    try:
        zone = ZoneInfo(timezone)
        if day is None:
            return None, None
        start = datetime.combine(day, time.min, tzinfo=zone).astimezone(UTC)
        after = (day_to or day) + timedelta(days=1)
        end = datetime.combine(after, time.min, tzinfo=zone).astimezone(UTC)
        return start, end
    except (ValueError, OverflowError, ZoneInfoNotFoundError) as error:
        raise InvalidInput("Некорректная дата или часовой пояс") from error


@dataclass(frozen=True)
class _HistoryTotals:
    """Счётчики одного периода без текстов писем и персональных данных отправителей.

    :ivar mailbox: Почтовый ящик для операции.
    :ivar start: Начальная граница.
    :ivar end: Конечная граница.
    :ivar status_filter: Фильтр по состоянию обработки.
    :ivar followup: Данные сопровождения КП.
    :ivar policy: Правила повторных обращений.
    :ivar snapshot: Снимок состояния.
    :ivar total: Общее число записей.
    :ivar requests: Число заявок.
    :ivar sent: Число отправленных сообщений.
    :ivar needs_attention: Требуется ли внимание оператора.
    """

    mailbox: str
    start: datetime | None
    end: datetime | None
    status_filter: MailHistoryStatus | None
    followup: FollowupFilter | None
    policy: FollowupPolicy
    snapshot: str
    total: int
    requests: int
    sent: int
    needs_attention: int


def _snapshot_columns() -> tuple[ColumnElement[str], ColumnElement[bool]]:
    """Учитывает незавершённые транзакции и исключает повтор после собственных записей.

    :returns: Выражения для снимка состояния письма.
    """
    return (
        cast(func.pg_current_snapshot(), Text).label("snapshot"),
        func.pg_current_xact_id_if_assigned().is_not(None).label("writing"),
    )


def _totals_query(criteria: list[ColumnElement[bool]]) -> Select:
    """Считает показатели всей выборки независимо от курсора страницы.

    :param criteria: Критерии поиска.
    :returns: Запрос к истории писем.
    """
    m, p = MailMessage, MailPendingOutgoing
    join = and_(p.mailbox == m.mailbox, p.message_id == m.message_id)
    return (
        select(
            *_snapshot_columns(),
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


def _page_query(
    mailbox: str,
    criteria: list[ColumnElement[bool]],
    limit: int,
    before: str | None,
    *,
    include_undated: bool,
    followups: Subquery,
) -> Select:
    """Выбирает ключи по индексу до загрузки текстов страницы и состояния отправки.

    :param mailbox: Почтовый ящик для операции.
    :param criteria: Критерии поиска.
    :param limit: Максимальное число элементов.
    :param before: Верхняя граница предыдущей страницы.
    :param include_undated: Включать ли записи без даты.
    :param followups: Подзапрос данных сопровождения.
    :returns: Запрос к истории писем.
    """
    m, p = MailMessage, MailPendingOutgoing
    join = and_(p.mailbox == m.mailbox, p.message_id == m.message_id)
    answer = aliased(m)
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
    if include_undated:
        undated = undated_keys.order_by(*order).limit(limit + 1)
        candidates = dated.union_all(undated).subquery()
    else:
        candidates = dated.subquery()
    return (
        select(
            m.message_id,
            m.uid,
            m.status,
            m.processing_error,
            m.review_text,
            m.review_urls,
            m.review_groups,
            m.manual_batch,
            m.processing_stage,
            m.search_providers,
            m.search_results,
            m.extracted_parameters,
            m.search_summary,
            m.comparison.is_not(None).label("has_comparison"),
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
            m.seller_type,
            m.listing_price_rub,
            m.markup_rub,
            m.vat_status,
            m.applied_vat_rate,
            m.added_vat_rub,
            m.offer_price_rub,
            m.received_at,
            m.received_at_source,
            m.sent_at,
            p.state.label("outgoing_state"),
            *followups.c,
            answer.subject.label("answer_subject"),
            answer.sender.label("answer_sender"),
            answer.request_text.label("answer_body"),
            *_snapshot_columns(),
        )
        .select_from(m)
        .join(candidates, candidates.c.message_id == m.message_id)
        .outerjoin(p, join)
        .outerjoin(followups, followups.c.request_id == m.message_id)
        .outerjoin(
            answer,
            and_(
                followups.c.answer_at.is_not(None),
                answer.mailbox == m.mailbox,
                answer.message_id == followups.c.response_id,
                answer.incoming_automated.is_not(True),
            ),
        )
        .where(m.mailbox == mailbox)
        .order_by(received.desc(), *order)
        .limit(limit + 1)
    )


def _history_entry(row: RowMapping, hours: WorkHours) -> MailHistoryEntry:
    """Собирает сохранённый расчёт без повторного применения текущих настроек.

    :param row: Строка выборки.
    :param hours: Рабочий календарь.
    :returns: Элемент истории заявок.
    """
    calculation = None
    if row["vat_status"] is not None:
        calculation = OfferCalculation(
            listing_price_rub=row["listing_price_rub"],
            markup_rub=row["markup_rub"],
            vat_status=VatStatus(row["vat_status"]),
            applied_vat_rate=row["applied_vat_rate"],
            added_vat_rub=row["added_vat_rub"],
            total_rub=row["offer_price_rub"],
        )
    computed = {
        "calculation", "review_groups", "manual_preview", "followup", "manager_email",
        "search_conditions",
    }
    fields = {key: row[key] for key in MailHistoryEntry.__annotations__ if key not in computed}
    fields["search_conditions"] = saved_searches(row["search_summary"])
    fields.update(review_groups=[], manual_preview=None, followup=followup_details(row, hours))
    request = EmailSearchRequest(row["subject"] or "", row["request_text"] or "")
    fields["manager_email"] = request.manager_email() if row["category"] != "other" else None
    if row["status"] in (NO_OFFER_STATUS, "cancelled"):
        fields["review_groups"] = review_groups(
            row["review_groups"], row["review_text"] or row["processing_error"] or "",
            row["review_urls"], row["request_text"] or "",
        ).groups
        if row["manual_batch"]:
            fields["manual_preview"] = OfferBatch.model_validate_json(row["manual_batch"])
    if row["review_text"] and row["status"] in (NO_OFFER_STATUS, "cancelled"):
        fields["processing_error"] = "\n\n".join(
            part for part in (row["processing_error"], row["review_text"]) if part
        )
    return type_cast(MailHistoryEntry, {**fields, "calculation": calculation})


async def history(
    session: AsyncSession,
    mailbox: str,
    day: date | None,
    timezone: str,
    limit: int,
    before: str | None,
    day_to: date | None = None,
    status_filter: MailHistoryStatus | None = None,
    followup: FollowupFilter | None = None,
    *,
    policy: FollowupPolicy = FollowupPolicy(),
    hours: WorkHours = WorkHours(),
) -> MailHistoryPage:
    """Читает страницу и счётчики заявок в текущей транзакции.

    :param session: Сессия базы данных для текущей операции.
    :param mailbox: Почтовый ящик для операции.
    :param day: Календарная дата.
    :param timezone: Часовой пояс расчёта.
    :param limit: Максимальное число элементов.
    :param before: Верхняя граница предыдущей страницы.
    :param day_to: Последняя дата периода.
    :param status_filter: Фильтр по состоянию обработки.
    :param followup: Данные сопровождения КП.
    :param policy: Правила повторных обращений.
    :param hours: Рабочий календарь.
    :returns: История писем с указателем продолжения.
    :raises InvalidInput: Почтовый ящик не настроен.
    """
    start, end = day_bounds(day, timezone, day_to)
    mailbox = mailbox.strip().casefold()
    if not mailbox:
        raise InvalidInput("Почтовый ящик не настроен")
    m = MailMessage
    login_notification = and_(
        m.sender.regexp_match(NO_REPLY_SENDER),
        m.subject.regexp_match(LOGIN_CODE_SUBJECT),
    )
    criteria: list[ColumnElement[bool]] = [
        m.mailbox == mailbox,
        m.incoming_automated.is_not(True),
        login_notification.is_not(True),
    ]
    if status_filter in ("all", "ignored_other"):
        # У служебных и ещё не восстановленных писем нет доступного содержимого.
        criteria.append(
            or_(
                m.category.is_distinct_from("other"),
                and_(m.status == "ignored_other", m.sender.is_not(None)),
            ),
        )
    else:
        criteria.append(m.category.is_distinct_from("other"))
    if start is not None:
        criteria.extend((m.received_at >= start, m.received_at < end))
    if status_filter is not None and status_filter != "all":
        outgoing = aliased(MailPendingOutgoing)
        overridden = (
            select(outgoing.message_id)
            .where(
                outgoing.mailbox == m.mailbox,
                outgoing.message_id == m.message_id,
                outgoing.state.in_(("unknown", "sending")),
            )
            .exists()
        )
        criteria.append(~overridden)
        if status_filter == "processing_error":
            criteria.extend((m.status == "failed_or_delivery_unknown", m.processing_error != ""))
        else:
            criteria.append(m.status == status_filter)
    followups = followup_rows(mailbox, policy)
    if followup is not None:
        criteria.append(matches_followup(followups, followup))
    query = _page_query(
        mailbox, criteria, limit, before, include_undated=start is None, followups=followups,
    )
    rows = (await session.execute(query)).mappings().all()
    # На каждом соединении храним только последние итоги. Любое изменение видимого
    # снимка PostgreSQL, в том числе в других таблицах, требует нового подсчёта.
    info = (await session.connection()).info
    stats = info.get("mail_history_totals")
    if (
        not isinstance(stats, _HistoryTotals)
        or not rows
        or rows[0]["writing"]
        or (stats.mailbox, stats.start, stats.end, stats.status_filter, stats.followup, stats.policy)
        != (mailbox, start, end, status_filter, followup, policy)
        or stats.snapshot != rows[0]["snapshot"]
    ):
        result = (await session.execute(_totals_query(criteria))).mappings().one()
        stats = _HistoryTotals(
            mailbox, start, end, status_filter, followup, policy, result["snapshot"], result["total"],
            result["requests"], result["sent"], result["needs_attention"],
        )
        if not result["writing"]:
            info["mail_history_totals"] = stats
    has_more = len(rows) > limit
    page = rows[:limit]
    return {
        "total": stats.total,
        "requests": stats.requests,
        "sent": stats.sent,
        "needs_attention": stats.needs_attention,
        "items": [_history_entry(row, hours) for row in page],
        "next_cursor": page[-1]["message_id"] if has_more else None,
    }


class PostgresMailHistory:
    """Читает историю почтового ящика и вложения из PostgreSQL.

    :ivar session: Сессия для выполнения операции.
    :ivar mailbox: Почтовый ящик для операции.
    :ivar policy: Правила обработки.
    :ivar hours: Рабочий календарь.
    """

    def __init__(
        self,
        session: AsyncSession,
        mailbox: str,
        policy: FollowupPolicy = FollowupPolicy(),
        hours: WorkHours = WorkHours(),
    ) -> None:
        """Принимает область чтения и сессию запроса.

        :param session: Сессия базы данных для текущей операции.
        :param mailbox: Почтовый ящик для операции.
        :param policy: Правила повторных обращений.
        :param hours: Рабочий календарь.
        """
        self.session = session
        self.mailbox = mailbox.strip().casefold()
        self.policy = policy
        self.hours = hours

    async def page(
        self,
        day: date | None,
        timezone: str,
        limit: int,
        before: str | None,
        day_to: date | None = None,
        status_filter: MailHistoryStatus | None = None,
        followup: FollowupFilter | None = None,
    ) -> MailHistoryPage:
        """Читает историю в порядке от новых сообщений к старым.

        :param day: Календарная дата.
        :param timezone: Часовой пояс расчёта.
        :param limit: Максимальное число элементов.
        :param before: Верхняя граница предыдущей страницы.
        :param day_to: Последняя дата периода.
        :param status_filter: Фильтр по состоянию обработки.
        :param followup: Данные сопровождения КП.
        :returns: История писем с указателем продолжения.
        """
        return await history(
            self.session, self.mailbox, day, timezone, limit, before, day_to, status_filter,
            followup, policy=self.policy, hours=self.hours,
        )

    async def comparison(self, message_id: str) -> OfferComparison | None:
        """Загружает детализацию отдельно от списка и только для заявок текущего ящика.

        :param message_id: Идентификатор сообщения.
        :returns: Сравнение предложений, если есть, иначе None.
        """
        return await self.session.scalar(
            select(MailMessage.comparison).where(
                MailMessage.mailbox == self.mailbox,
                MailMessage.message_id == message_id,
                MailMessage.category == "request",
            ),
        )

    async def attachment(self, message_id: str) -> bytes | None:
        """Возвращает PDF только для почтовой заявки в настроенном ящике.

        :param message_id: Идентификатор сообщения.
        :returns: Содержимое файла, если есть, иначе None.
        """
        content = await self.session.scalar(
            select(MailMessage.response_pdf).where(
                MailMessage.mailbox == self.mailbox,
                MailMessage.message_id == message_id,
                MailMessage.category == "request",
            )
        )
        return bytes(content) if content is not None else None
