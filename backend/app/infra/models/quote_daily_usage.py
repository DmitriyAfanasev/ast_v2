from datetime import date
from uuid import UUID

from sqlalchemy import CheckConstraint, Date, ForeignKey, Integer
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base


class QuoteDailyUsage(Base):
    """Считает принятые запросы пользователя за календарный день.

    :cvar __tablename__: Имя таблицы в базе данных.
    :cvar __table_args__: Ограничения или индексы таблицы.
    :ivar user_id: Идентификатор пользователя.
    :ivar local_date: Дата в рабочем часовом поясе.
    :ivar used: Израсходованная часть лимита.
    """

    __tablename__ = "quote_daily_usage"
    __table_args__ = (CheckConstraint("used > 0", name="ck_quote_daily_usage_positive"),)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("auth_users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    local_date: Mapped[date] = mapped_column(Date, primary_key=True)
    used: Mapped[int] = mapped_column(Integer)
