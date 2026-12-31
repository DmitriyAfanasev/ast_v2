from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    LargeBinary,
    Numeric,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.models.base import Base
from app.mail.search_parameters import VehicleParameters
from app.offers.progress import OfferComparison, ProviderResults


class MailMessage(Base):
    """Описывает письмо, его обработку, ответ и связанное объявление.

    :cvar __tablename__: Имя таблицы в базе данных.
    :cvar __table_args__: Ограничения или индексы таблицы.
    :ivar mailbox: Почтовый ящик для операции.
    :ivar message_id: Идентификатор сообщения.
    :ivar uid: Номер письма в текущем поколении ящика.
    :ivar validity: Поколение ящика IMAP (UIDVALIDITY).
    :ivar status: Состояние обработки.
    :ivar processing_error: Описание ошибки обработки.
    :ivar review_urls: Ссылки для ручного выбора.
    :ivar review_text: Текст для проверки оператором.
    :ivar review_groups: Группы вариантов для ручного выбора.
    :ivar manual_batch: Пакет предложений ручного подбора.
    :ivar manual_pdfs: PDF ручного подбора.
    :ivar selected_listing_url: Ссылка на выбранное объявление.
    :ivar processing_stage: Текущий этап обработки.
    :ivar search_providers: Состояния поисковых площадок.
    :ivar search_results: Результаты поиска по площадкам.
    :ivar extracted_parameters: Параметры, извлечённые из письма.
    :ivar comparison: Сравнение рассмотренных объявлений.
    :ivar processing_started_at: Момент начала обработки.
    :ivar processing_finished_at: Момент завершения обработки.
    :ivar search_started_at: Момент начала поиска.
    :ivar search_finished_at: Момент окончания поиска.
    :ivar processing_claim: Токен захвата на обработку.
    :ivar incoming_references: Ссылки на предыдущие письма.
    :ivar incoming_participants: Участники переписки.
    :ivar incoming_automated: Признак автоматического письма.
    :ivar incoming_parse_error: Признак ошибки разбора письма.
    :ivar category: Категория обращения.
    :ivar sender: Адрес отправителя письма.
    :ivar subject: Тема письма.
    :ivar request_text: Текст входящего обращения.
    :ivar response_text: Текст подготовленного ответа.
    :ivar response_has_pdf: Есть ли в ответе PDF.
    :ivar response_pdf: PDF для ответа.
    :ivar listing_url: Ссылка на объявление.
    :ivar seller_type: Категория продавца.
    :ivar listing_price_rub: Цена объявления в рублях.
    :ivar markup_rub: Сумма наценки в рублях.
    :ivar vat_status: Подтверждение включения НДС.
    :ivar applied_vat_rate: Применённая ставка НДС.
    :ivar added_vat_rub: Добавленный НДС в рублях.
    :ivar listing_city: Город из объявления.
    :ivar offer_vehicle: Автомобиль из предложения.
    :ivar search_summary: Сводка результатов подбора.
    :ivar offer_price_rub: Цена КП в рублях.
    :ivar received_at: Время получения письма сервером.
    :ivar received_at_source: Источник времени получения письма.
    :ivar sent_at: Момент отправки письма.
    :ivar created_at: Момент создания записи.
    :ivar updated_at: Момент последнего изменения.
    """

    __tablename__ = "mail_messages"
    __table_args__ = (
        CheckConstraint("category IS NULL OR category IN ('request', 'other', 'uncertain')"),
        CheckConstraint("received_at_source IS NULL OR received_at_source IN ('imap', 'observed')"),
        Index("mail_messages_history", "mailbox", text("received_at DESC"), text("uid DESC")),
        Index(
            "mail_messages_pending_processing",
            "mailbox",
            "validity",
            "uid",
            postgresql_where=text("status = 'pending_processing'"),
        ),
    )
    mailbox: Mapped[str] = mapped_column(Text, primary_key=True)
    message_id: Mapped[str] = mapped_column(Text, primary_key=True)
    uid: Mapped[int] = mapped_column(BigInteger)
    validity: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(Text)
    processing_error: Mapped[str | None] = mapped_column(Text)
    review_urls: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    review_text: Mapped[str | None] = mapped_column(Text)
    review_groups: Mapped[str | None] = mapped_column(Text)
    manual_batch: Mapped[str | None] = mapped_column(Text)
    manual_pdfs: Mapped[list[bytes] | None] = mapped_column(ARRAY(LargeBinary))
    selected_listing_url: Mapped[str | None] = mapped_column(Text)
    processing_stage: Mapped[str | None] = mapped_column(Text)
    search_providers: Mapped[dict[str, str] | None] = mapped_column(JSONB(none_as_null=True))
    search_results: Mapped[ProviderResults | None] = mapped_column(JSONB(none_as_null=True))
    extracted_parameters: Mapped[list[VehicleParameters | None] | None] = mapped_column(
        JSONB(none_as_null=True), deferred=True,
    )
    comparison: Mapped[OfferComparison | None] = mapped_column(JSONB(none_as_null=True), deferred=True)
    processing_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    processing_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    search_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    search_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    processing_claim: Mapped[UUID | None] = mapped_column(Uuid)
    incoming_references: Mapped[str | None] = mapped_column(Text)
    incoming_participants: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    incoming_automated: Mapped[bool | None] = mapped_column(Boolean)
    incoming_parse_error: Mapped[bool | None] = mapped_column(Boolean)
    category: Mapped[str | None] = mapped_column(Text)
    sender: Mapped[str | None] = mapped_column(Text)
    subject: Mapped[str | None] = mapped_column(Text)
    request_text: Mapped[str | None] = mapped_column(Text)
    response_text: Mapped[str | None] = mapped_column(Text)
    response_has_pdf: Mapped[bool | None] = mapped_column(Boolean)
    response_pdf: Mapped[bytes | None] = mapped_column(LargeBinary)
    listing_url: Mapped[str | None] = mapped_column(Text)
    seller_type: Mapped[str | None] = mapped_column(Text)
    listing_price_rub: Mapped[Decimal | None] = mapped_column(Numeric)
    markup_rub: Mapped[Decimal | None] = mapped_column(Numeric)
    vat_status: Mapped[str | None] = mapped_column(Text)
    applied_vat_rate: Mapped[Decimal | None] = mapped_column(Numeric)
    added_vat_rub: Mapped[Decimal | None] = mapped_column(Numeric)
    listing_city: Mapped[str | None] = mapped_column(Text)
    offer_vehicle: Mapped[str | None] = mapped_column(Text)
    search_summary: Mapped[str | None] = mapped_column(Text)
    offer_price_rub: Mapped[Decimal | None] = mapped_column(Numeric)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at_source: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
