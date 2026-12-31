"""Заявки и outbox изменяются в одной транзакции PostgreSQL."""

from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import Date, cast, func, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql import ColumnElement

from app.domain.quote_contacts import QuoteContacts
from app.infra.models import QuoteDailyUsage, QuoteOutbox, QuoteOwner, QuoteRecord, QuoteVehicle
from app.quotes.models import Quote, QuoteBranding, QuoteStage, RequestSource, Status, VehicleInfo
from app.quotes.quota import DAILY_QUOTE_LIMIT, QUOTE_QUOTA_TIMEZONE, QuoteQuotaExceeded


def _quota_local_date() -> ColumnElement[date]:
    """Определяет календарный день квоты по времени начала SQL-запроса.

    :returns: Выражение локальной даты для квоты.
    """
    return cast(
        func.timezone(QUOTE_QUOTA_TIMEZONE, func.statement_timestamp()),
        Date,
    )


class PostgresQuotes:
    """Реализует хранение и переходы состояний заявок в PostgreSQL.

    :ivar session: Сессия базы данных для текущей операции.
    """

    def __init__(self, session: AsyncSession) -> None:
        """Принимает сессию БД, транзакциями которой управляет сам.

        :param session: Сессия базы данных для текущей операции.
        """
        self.session = session

    @staticmethod
    def to_quote(record: QuoteRecord, vehicle: QuoteVehicle | None = None) -> Quote:
        """Собирает доменную заявку из строки БД и необязательных данных автомобиля.

        :param record: Запись для обработки.
        :param vehicle: Обозначение автомобиля.
        :returns: Заявка на подготовку КП.
        """
        contacts = QuoteContacts(
            manager_name=record.manager_name,
            manager_phone=record.manager_phone,
            manager_email=record.manager_email,
        )
        return Quote(
            id=record.id,
            url=record.url,
            platform=record.platform,
            status=Status(record.status),
            attempt=record.attempt,
            error=record.error,
            result_key=record.result_key,
            created_at=record.created_at,
            request_source=record.request_source,
            updated_at=record.updated_at,
            vehicle_make=vehicle.make if vehicle else None,
            vehicle_model=vehicle.model if vehicle else None,
            vehicle_year=vehicle.year if vehicle else None,
            manual_price_rub=record.manual_price_rub,
            equipment=record.equipment,
            branding=QuoteBranding(record.branding),
            include_company_details=record.include_company_details,
            processing_stage=QuoteStage(record.processing_stage)
            if record.processing_stage
            else None,
            processing_started_at=record.processing_started_at,
            search_finished_at=record.search_finished_at,
            processing_finished_at=record.processing_finished_at,
            photo_seconds=record.photo_seconds,
            contacts=contacts if contacts.has_values else None,
        )

    async def get_daily_usage(self, user_id: UUID) -> int:
        """Читает дневной счётчик пользователя, возвращая ноль при отсутствии записи.

        :param user_id: Идентификатор пользователя.
        :returns: Число заявок за сутки.
        """
        async with self.session.begin():
            used = await self.session.scalar(
                select(QuoteDailyUsage.used).where(
                    QuoteDailyUsage.user_id == user_id,
                    QuoteDailyUsage.local_date == _quota_local_date(),
                ),
            )
        return used or 0

    async def _consume_quota(self, user_id: UUID) -> None:
        """Списывает один запрос в транзакции заявки или сообщает об исчерпанной квоте.

        :param user_id: Идентификатор пользователя.
        :raises QuoteQuotaExceeded: Исчерпана квота на КП.
        """
        used = await self.session.scalar(
            insert(QuoteDailyUsage)
            .values(user_id=user_id, local_date=_quota_local_date(), used=1)
            .on_conflict_do_update(
                index_elements=[QuoteDailyUsage.user_id, QuoteDailyUsage.local_date],
                set_={"used": QuoteDailyUsage.used + 1},
                where=QuoteDailyUsage.used < DAILY_QUOTE_LIMIT,
            )
            .returning(QuoteDailyUsage.used),
        )
        if used is None:
            raise QuoteQuotaExceeded

    async def create(
        self,
        url: str,
        platform: str,
        user_id: UUID | None = None,
        *,
        request_source: RequestSource = "browser",
        manual_price_rub: Decimal | None = None,
        equipment: list[str] | None = None,
        branding: QuoteBranding = QuoteBranding.AST,
        include_company_details: bool = False,
        enforce_daily_limit: bool = False,
        contacts: QuoteContacts | None = None,
    ) -> Quote:
        """Создаёт заявку, владельца и outbox в одной транзакции со списанием квоты.

        :param url: Адрес ресурса.
        :param platform: Площадка объявления.
        :param user_id: Идентификатор пользователя.
        :param request_source: Канал создания заявки пользователя.
        :param manual_price_rub: Цена менеджера в рублях или None для расчёта.
        :param equipment: Опции оснащения автомобиля.
        :param branding: Вариант оформления КП.
        :param include_company_details: Добавлять ли страницу с реквизитами компании.
        :param enforce_daily_limit: Применять ли суточное ограничение.
        :param contacts: Контакты менеджера или None без персональных данных.
        :returns: Заявка на подготовку КП.
        """
        async with self.session.begin():
            if enforce_daily_limit and user_id is not None:
                await self._consume_quota(user_id)
            contacts = contacts or QuoteContacts()
            record = QuoteRecord(
                id=uuid4(),
                url=url,
                platform=platform,
                status="queued",
                request_source=request_source if user_id is not None else None,
                attempt=1,
                manual_price_rub=manual_price_rub,
                equipment=equipment,
                branding=branding.value,
                include_company_details=include_company_details,
                manager_name=contacts.manager_name,
                manager_phone=contacts.manager_phone,
                manager_email=contacts.manager_email,
            )
            self.session.add(record)
            await self.session.flush()
            self.session.add(QuoteOutbox(quote_id=record.id, attempt=1))
            if user_id is not None:
                self.session.add(QuoteOwner(quote_id=record.id, user_id=user_id))
            return self.to_quote(record)

    async def owned_by(self, quote_id: UUID, user_id: UUID) -> bool:
        """Проверяет принадлежность заявки аккаунту.

        :param quote_id: Идентификатор заявки на КП.
        :param user_id: Идентификатор пользователя.
        :returns: True, если владелец совпадает.
        """
        async with self.session.begin():
            return bool(
                await self.session.scalar(
                    select(QuoteOwner.quote_id).where(
                        QuoteOwner.quote_id == quote_id, QuoteOwner.user_id == user_id
                    )
                )
            )

    async def list_for_user(
        self,
        user_id: UUID,
        limit: int,
        before: UUID | None = None,
    ) -> list[Quote]:
        """Возвращает страницу заявок пользователя по курсору времени и UUID.

        :param user_id: Идентификатор пользователя.
        :param limit: Максимальное число элементов.
        :param before: Курсор предыдущей страницы или None для первой.
        :returns: Заявки пользователя.
        """
        query = (
            select(QuoteRecord, QuoteVehicle)
            .join(QuoteOwner, QuoteOwner.quote_id == QuoteRecord.id)
            .outerjoin(QuoteVehicle, QuoteVehicle.quote_id == QuoteRecord.id)
            .where(QuoteOwner.user_id == user_id)
        )
        if before is not None:
            anchor = aliased(QuoteRecord)
            owner = aliased(QuoteOwner)
            cursor = (
                select(anchor.created_at, anchor.id)
                .join(owner, owner.quote_id == anchor.id)
                .where(anchor.id == before, owner.user_id == user_id)
                .scalar_subquery()
            )
            query = query.where(tuple_(QuoteRecord.created_at, QuoteRecord.id) < cursor)
        query = query.order_by(QuoteRecord.created_at.desc(), QuoteRecord.id.desc()).limit(limit)
        async with self.session.begin():
            return [
                self.to_quote(record, vehicle)
                for record, vehicle in (await self.session.execute(query)).all()
            ]

    async def get_many_for_user(self, user_id: UUID, quote_ids: list[UUID]) -> list[Quote]:
        """Возвращает только заявки пользователя из запрошенного набора.

        :param user_id: Идентификатор пользователя.
        :param quote_ids: Идентификаторы заявок на КП.
        :returns: Заявки пользователя.
        """
        query = (
            select(QuoteRecord, QuoteVehicle)
            .join(QuoteOwner, QuoteOwner.quote_id == QuoteRecord.id)
            .outerjoin(QuoteVehicle, QuoteVehicle.quote_id == QuoteRecord.id)
            .where(QuoteOwner.user_id == user_id, QuoteRecord.id.in_(quote_ids))
        )
        async with self.session.begin():
            return [
                self.to_quote(record, vehicle)
                for record, vehicle in (await self.session.execute(query)).all()
            ]

    async def get(self, quote_id: UUID) -> Quote | None:
        """Читает заявку и сведения об автомобиле.

        :param quote_id: Идентификатор заявки на КП.
        :returns: Заявка на КП, если есть, иначе None.
        """
        async with self.session.begin():
            row = (
                await self.session.execute(
                    select(QuoteRecord, QuoteVehicle)
                    .outerjoin(QuoteVehicle, QuoteVehicle.quote_id == QuoteRecord.id)
                    .where(QuoteRecord.id == quote_id)
                )
            ).first()
            return self.to_quote(*row) if row else None

    async def retry(self, quote_id: UUID, *, quota_user_id: UUID | None = None) -> Quote | None:
        """Ставит упавшую заявку в очередь, списывая квоту при указанном пользователе.

        :param quote_id: Идентификатор заявки на КП.
        :param quota_user_id: Пользователь, для которого учитывается квота.
        :returns: Заявка на КП, если есть, иначе None.
        """
        async with self.session.begin():
            record = await self.session.scalar(
                update(QuoteRecord)
                .where(QuoteRecord.id == quote_id, QuoteRecord.status == "failed")
                .values(
                    status="queued",
                    attempt=QuoteRecord.attempt + 1,
                    error=None,
                    processing_stage=None,
                    processing_started_at=None,
                    search_finished_at=None,
                    processing_finished_at=None,
                    photo_seconds=None,
                    updated_at=func.now(),
                )
                .returning(QuoteRecord)
            )
            if record:
                if quota_user_id is not None:
                    await self._consume_quota(quota_user_id)
                self.session.add(QuoteOutbox(quote_id=record.id, attempt=record.attempt))
                return self.to_quote(record)
            return None

    async def begin(self, quote_id: UUID, attempt: int) -> Quote | None:
        """Начинает совпадающую попытку и сбрасывает прежнее завершение поиска.

        :param quote_id: Идентификатор заявки на КП.
        :param attempt: Номер попытки обработки.
        :returns: Заявка на КП, если есть, иначе None.
        """
        async with self.session.begin():
            record = await self.session.scalar(
                update(QuoteRecord)
                .where(
                    QuoteRecord.id == quote_id,
                    QuoteRecord.attempt == attempt,
                    QuoteRecord.status.in_(["queued", "processing"]),
                )
                .values(
                    status="processing",
                    processing_stage=QuoteStage.LOADING_LISTING,
                    processing_started_at=func.coalesce(
                        QuoteRecord.processing_started_at, func.now()
                    ),
                    search_finished_at=None,
                    photo_seconds=None,
                    updated_at=func.now(),
                )
                .returning(QuoteRecord)
            )
            return self.to_quote(record) if record else None

    async def set_stage(
        self,
        quote_id: UUID,
        attempt: int,
        stage: QuoteStage,
        vehicle: VehicleInfo | None = None,
        photo_seconds: int | None = None,
    ) -> None:
        """Сохраняет этап и время завершения поиска для текущей попытки.

        :param quote_id: Идентификатор заявки на КП.
        :param attempt: Номер попытки обработки.
        :param stage: Этап обработки заявки.
        :param vehicle: Обозначение автомобиля.
        :param photo_seconds: Длительность подготовки снимков в секундах.
        """
        async with self.session.begin():
            statement = (
                update(QuoteRecord)
                .where(
                    QuoteRecord.id == quote_id,
                    QuoteRecord.attempt == attempt,
                    QuoteRecord.status == "processing",
                )
                .values(processing_stage=stage, updated_at=func.now())
            )
            if stage == QuoteStage.PREPARING_PHOTOS:
                statement = statement.values(
                    search_finished_at=func.coalesce(QuoteRecord.search_finished_at, func.now())
                )
            if photo_seconds is not None:
                statement = statement.values(photo_seconds=photo_seconds)
            changed = await self.session.scalar(statement.returning(QuoteRecord.id))
            if changed and vehicle is not None:
                await self._save_vehicle(quote_id, vehicle)

    async def complete(
        self,
        quote_id: UUID,
        attempt: int,
        key: str,
        vehicle: VehicleInfo | None = None,
    ) -> None:
        """Фиксирует готовый PDF и заменяет сведения об автомобиле.

        :param quote_id: Идентификатор заявки на КП.
        :param attempt: Номер попытки обработки.
        :param key: Ключ записи.
        :param vehicle: Обозначение автомобиля.
        """
        async with self.session.begin():
            changed = await self.session.scalar(
                update(QuoteRecord)
                .where(
                    QuoteRecord.id == quote_id,
                    QuoteRecord.attempt == attempt,
                    QuoteRecord.status == "processing",
                )
                .values(
                    status="ready",
                    result_key=key,
                    error=None,
                    search_finished_at=func.coalesce(QuoteRecord.search_finished_at, func.now()),
                    processing_finished_at=func.now(),
                    updated_at=func.now(),
                )
                .returning(QuoteRecord.id)
            )
            if changed and vehicle is not None:
                await self._save_vehicle(quote_id, vehicle)

    async def _save_vehicle(self, quote_id: UUID, vehicle: VehicleInfo) -> None:
        """Обновляет автомобиль в транзакции активной попытки.

        :param quote_id: Идентификатор заявки на КП.
        :param vehicle: Обозначение автомобиля.
        """
        statement = insert(QuoteVehicle).values(
            quote_id=quote_id, make=vehicle.make, model=vehicle.model, year=vehicle.year
        )
        await self.session.execute(
            statement.on_conflict_do_update(
                index_elements=[QuoteVehicle.quote_id],
                set_={
                    "make": statement.excluded.make,
                    "model": statement.excluded.model,
                    "year": statement.excluded.year,
                },
            )
        )

    async def fail(
        self,
        quote_id: UUID,
        attempt: int,
        message: str,
        retry: bool,
    ) -> None:
        """Завершает попытку ошибкой и при повторе создаёт задание outbox.

        :param quote_id: Идентификатор заявки на КП.
        :param attempt: Номер попытки обработки.
        :param message: Сообщение для обработки.
        :param retry: Разрешён ли повтор.
        """
        async with self.session.begin():
            record = await self.session.scalar(
                update(QuoteRecord)
                .where(
                    QuoteRecord.id == quote_id,
                    QuoteRecord.attempt == attempt,
                    QuoteRecord.status == "processing",
                )
                .values(
                    status="queued" if retry else "failed",
                    attempt=QuoteRecord.attempt + int(retry),
                    error=message,
                    processing_stage=None if retry else QuoteRecord.processing_stage,
                    processing_started_at=None if retry else QuoteRecord.processing_started_at,
                    search_finished_at=(
                        None if retry else func.coalesce(QuoteRecord.search_finished_at, func.now())
                    ),
                    photo_seconds=None if retry else QuoteRecord.photo_seconds,
                    processing_finished_at=None if retry else func.now(),
                    updated_at=func.now(),
                )
                .returning(QuoteRecord)
            )
            if record and retry:
                self.session.add(QuoteOutbox(quote_id=record.id, attempt=record.attempt))
