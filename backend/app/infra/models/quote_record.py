from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    Integer,
    Numeric,
    Text,
    false,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base
from app.quotes.models import RequestSource


class QuoteRecord(Base):
    """Хранит заявку на КП, её состояние, попытки и этапы обработки.

    :cvar __tablename__: Имя таблицы в базе данных.
    :cvar __table_args__: Ограничения или индексы таблицы.
    :ivar id: Идентификатор записи.
    :ivar url: Адрес ресурса.
    :ivar platform: Площадка объявления.
    :ivar status: Состояние обработки.
    :ivar attempt: Номер попытки обработки.
    :ivar error: Сведения о сбое.
    :ivar result_key: Ключ итогового файла в хранилище.
    :ivar manual_price_rub: Цена менеджера в рублях или None для расчёта.
    :ivar equipment: Опции оснащения автомобиля.
    :ivar branding: Вариант оформления КП.
    :ivar include_company_details: Добавлять ли страницу с реквизитами компании.
    :ivar manager_name: Имя менеджера.
    :ivar manager_phone: Телефон менеджера.
    :ivar manager_email: Электронная почта менеджера.
    :ivar processing_stage: Текущий этап обработки.
    :ivar processing_started_at: Момент начала обработки.
    :ivar search_finished_at: Момент окончания поиска.
    :ivar processing_finished_at: Момент завершения обработки.
    :ivar created_at: Момент создания записи.
    :ivar photo_seconds: Длительность подготовки снимков в секундах.
    :ivar updated_at: Момент последнего изменения.
    """

    __tablename__ = "quotes"
    __table_args__ = (
        CheckConstraint("status IN ('queued', 'processing', 'ready', 'failed')"),
        CheckConstraint("attempt > 0"),
        CheckConstraint("branding IN ('ast', 'anonymous')", name="ck_quotes_branding"),
        CheckConstraint(
            "manual_price_rub > 0 AND manual_price_rub <= 9999999999.99",
            name="ck_quotes_manual_price_rub",
        ),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    request_source: Mapped[RequestSource | None] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text)
    platform: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    attempt: Mapped[int] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    result_key: Mapped[str | None] = mapped_column(Text)
    manual_price_rub: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    equipment: Mapped[list[str] | None] = mapped_column(JSON)
    branding: Mapped[str] = mapped_column(Text, server_default="ast")
    include_company_details: Mapped[bool] = mapped_column(server_default=false())
    manager_name: Mapped[str | None] = mapped_column(Text)
    manager_phone: Mapped[str | None] = mapped_column(Text)
    manager_email: Mapped[str | None] = mapped_column(Text)
    processing_stage: Mapped[str | None] = mapped_column(Text)
    processing_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    search_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    processing_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    photo_seconds: Mapped[int | None] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
