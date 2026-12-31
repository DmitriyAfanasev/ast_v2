"""Административный просмотр аккаунтов в PostgreSQL."""

from uuid import UUID

from sqlalchemy import and_, delete, func, or_, select, text, true, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts.management import AccountPage, ManagedAccount
from app.accounts.models import AccountProfile
from app.domain.errors import EntityNotFound
from app.infra.models import QuoteOwner, QuoteRecord, Session, User, UserRole
from app.quotes.quota import QUOTE_QUOTA_TIMEZONE


class PostgresManagedAccounts:
    """Читает профили и статистику заявок, атомарно блокирует аккаунты.

    :ivar session: Сессия базы данных для текущей операции.
    """

    def __init__(self, session: AsyncSession) -> None:
        """Принимает сессию БД на время запроса.

        :param session: Сессия базы данных для текущей операции.
        """
        self.session = session

    async def list_accounts(
        self,
        query: str,
        offset: int,
        limit: int,
        *,
        active: bool | None = None,
        email_confirmed: bool | None = None,
    ) -> AccountPage:
        """Считает созданные заявки за всё время и текущий месяц по времени Самары.

        :param query: Параметры запроса.
        :param offset: Смещение от начала выборки.
        :param limit: Максимальное число элементов.
        :param active: Отбор по активности или None без фильтра.
        :param email_confirmed: Отбор по подтверждению почты или None без фильтра.
        :returns: Страница учётных записей.
        """
        fields = (
            User.email,
            User.first_name,
            User.last_name,
            User.middle_name,
            User.phone,
            User.telegram,
            User.max_contact,
        )
        condition = (
            or_(*(field.icontains(query, autoescape=True) for field in fields)) if query else true()
        )
        if active is not None:
            condition = and_(condition, User.active == active)
        if email_confirmed is not None:
            condition = and_(condition, User.email_confirmed == email_confirmed)
        month_start = func.timezone(
            QUOTE_QUOTA_TIMEZONE,
            func.date_trunc(
                "month",
                func.timezone(QUOTE_QUOTA_TIMEZONE, func.statement_timestamp()),
            ),
        )
        month_end = func.timezone(
            QUOTE_QUOTA_TIMEZONE,
            func.date_trunc(
                "month",
                func.timezone(QUOTE_QUOTA_TIMEZONE, func.statement_timestamp()),
            )
            + text("interval '1 month'"),
        )
        async with self.session.begin():
            total = await self.session.scalar(
                select(func.count()).select_from(User).where(condition)
            )
            users = (
                await self.session.scalars(
                    select(User)
                    .where(condition)
                    .order_by(User.created_at.desc(), User.id)
                    .offset(offset)
                    .limit(limit),
                )
            ).all()
            ids = [user.id for user in users]
            counts = (
                await self.session.execute(
                    select(
                        QuoteOwner.user_id,
                        func.count(QuoteRecord.id),
                        func.count(QuoteRecord.id).filter(
                            QuoteRecord.created_at >= month_start,
                            QuoteRecord.created_at < month_end,
                        ),
                    )
                    .join(QuoteRecord, QuoteRecord.id == QuoteOwner.quote_id)
                    .where(QuoteOwner.user_id.in_(ids))
                    .group_by(QuoteOwner.user_id),
                )
            ).all()
            statistics = {row[0]: (row[1], row[2]) for row in counts}
            roles: dict[UUID, list[str]] = {}
            for user_id, role in (
                await self.session.execute(
                    select(UserRole.user_id, UserRole.role_name)
                    .where(UserRole.user_id.in_(ids))
                    .order_by(UserRole.role_name),
                )
            ).all():
                roles.setdefault(user_id, []).append(role)
            items = [
                _to_account(user, roles.get(user.id, []), statistics.get(user.id, (0, 0)))
                for user in users
            ]
        return AccountPage(items=items, total=total or 0)

    async def set_active(self, user_id: UUID, active: bool) -> None:
        """Меняет активность и отзывает сессии под блокировкой строки аккаунта.

        :param user_id: Идентификатор пользователя.
        :param active: Признак активности.
        :raises EntityNotFound: Пользователь не найден.
        """
        async with self.session.begin():
            saved = await self.session.scalar(
                update(User).where(User.id == user_id).values(active=active).returning(User.id),
            )
            if saved is None:
                raise EntityNotFound("Пользователь не найден")
            if not active:
                await self.session.execute(delete(Session).where(Session.user_id == user_id))


def _to_account(user: User, roles: list[str], counts: tuple[int, int]) -> ManagedAccount:
    """Собирает публичные данные аккаунта без пароля и токенов.

    :param user: Пользователь, выполняющий операцию.
    :param roles: Назначенные роли.
    :param counts: Количество по каждому идентификатору.
    :returns: Карточка учётной записи.
    """
    return ManagedAccount(
        id=user.id,
        email=user.email,
        active=user.active,
        email_confirmed=user.email_confirmed,
        created_at=user.created_at,
        profile=AccountProfile(
            first_name=user.first_name,
            last_name=user.last_name,
            middle_name=user.middle_name,
            phone=user.phone,
            telegram=user.telegram,
            max_contact=user.max_contact,
        ),
        roles=roles,
        quotes_total=counts[0],
        quotes_month=counts[1],
    )
