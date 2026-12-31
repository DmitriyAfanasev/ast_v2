"""Решения сотрудника, отмена и повторная подготовка."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import and_, delete, func, or_, select, update

from app.domain.errors import EntityNotFound, InvalidListing, StateConflict
from app.infra.mail.context import (
    ClaimedMail,
    MailContext,
    finish_timing,
    pending_request,
)
from app.infra.models import (
    MailCursor,
    MailMessage,
    MailPendingReadFlag,
)
from app.mail.models import NO_OFFER_STATUS, MailDecision, MailRetryResult
from app.mail.review import ListingPick, OfferBatch, review_groups
from app.offers.diagnostics.report import legacy_review_urls
from app.offers.progress import OfferStage
from app.quotes.links import resolve_link


@dataclass(frozen=True)
class MailReviewRepository:
    """Решения сотрудника, отмена и повторная подготовка.

    :ivar context: Сессия и настройки обработки почты.
    """

    context: MailContext

    async def cancel_request(self, message_id: str) -> None:
        """Атомарно отзывает захват до отправки и сохраняет историю при повторной отмене.

        :param message_id: Идентификатор сообщения.
        :raises EntityNotFound: Заявка не найдена.
        :raises StateConflict: Обработка заявки уже завершена. Отменить поиск нельзя.
        """
        target = self.context.message_filter(MailMessage, message_id)
        async with self.context.session.begin():
            cancelled = await self.context.session.scalar(
                update(MailMessage)
                .where(
                    *target,
                    MailMessage.status.in_(("pending_processing", "processing")),
                    ~self.context.has_outgoing(),
                )
                .values(
                    status="cancelled",
                    manual_batch=None,
                    manual_pdfs=None,
                    processing_claim=None,
                    processing_stage=None,
                    search_providers=None,
                    search_results=None,
                    updated_at=func.now(),
                    **finish_timing(),
                )
                .returning(MailMessage.message_id),
            )
            if cancelled is not None:
                return
            current = await self.context.session.scalar(select(MailMessage.status).where(*target))
            if current is None:
                raise EntityNotFound("Заявка не найдена")
            if current != "cancelled":
                raise StateConflict("Обработка заявки уже завершена. Отменить поиск нельзя.")

    async def is_cancelled(self, message_id: str) -> bool:
        """Читает признак отмены в отдельной короткой транзакции воркера.

        :param message_id: Идентификатор сообщения.
        :returns: True, если поступила отмена.
        """
        async with self.context.session.begin():
            current = await self.context.session.scalar(
                select(MailMessage.status).where(
                    *self.context.message_filter(MailMessage, message_id)
                ),
            )
            return current == "cancelled"

    async def decide(self, message_id: str, category: MailDecision) -> None:
        """Атомарно подтверждает тип письма или возвращает пропущенное в очередь один раз.

        :param message_id: Идентификатор сообщения.
        :param category: Категория обращения.
        :raises StateConflict: Ящик не готов, данные неполны или решение уже принято.
        :raises EntityNotFound: Письмо не найдено.
        """
        target = self.context.message_filter(MailMessage, message_id)
        async with self.context.session.begin():
            cursor = await self.context.session.get(MailCursor, self.context.mailbox)
            if cursor is None or cursor.validity is None:
                raise StateConflict("Почтовый ящик ещё не готов к обработке.")
            eligible = and_(
                MailMessage.status == "classification_uncertain",
                MailMessage.category == "uncertain",
            )
            if category == MailDecision.REQUEST:
                eligible = or_(
                    eligible,
                    and_(MailMessage.status == "ignored_other", MailMessage.category == "other"),
                )
            change = update(MailMessage).where(
                *target,
                MailMessage.validity == cursor.validity,
                eligible,
                MailMessage.incoming_automated.is_not(True),
                MailMessage.incoming_parse_error.is_not(True),
                self.context.unanswered(),
            )
            if category == MailDecision.REQUEST:
                change = change.where(
                    MailMessage.request_text.regexp_match(r"\S"),
                    MailMessage.sender.regexp_match(r"\S"),
                ).values(category="request", **pending_request())
            else:
                change = change.values(
                    category="other",
                    status="ignored_other",
                    processing_error=None,
                    processing_stage=None,
                    updated_at=func.now(),
                )
            uid = await self.context.session.scalar(change.returning(MailMessage.uid))
            if uid is None:
                existing = await self.context.session.scalar(
                    select(MailMessage.status).where(*target)
                )
                if existing is None:
                    raise EntityNotFound("Письмо не найдено.")
                if existing not in ("classification_uncertain", "ignored_other"):
                    raise StateConflict("Тип письма уже определён.")
                raise StateConflict("Проверьте ящик, отправителя, текст письма и наличие ответа.")
            await self.context.session.execute(
                delete(MailPendingReadFlag).where(
                    MailPendingReadFlag.mailbox == self.context.mailbox,
                    MailPendingReadFlag.validity == cursor.validity,
                    MailPendingReadFlag.uid == uid,
                ),
            )

    async def _lock_review(self, message_id: str) -> MailMessage:
        """Блокирует доступную для выбора заявку до завершения текущей транзакции.

        :param message_id: Идентификатор сообщения.
        :returns: Заблокированная запись заявки.
        :raises StateConflict: Ящик недоступен или состояние заявки не допускает выбора.
        :raises EntityNotFound: Заявка не найдена.
        """
        target = self.context.message_filter(MailMessage, message_id)
        cursor = await self.context.session.get(MailCursor, self.context.mailbox)
        if cursor is None or cursor.validity is None:
            raise StateConflict("Почтовый ящик недоступен.")
        row = await self.context.session.scalar(
            select(MailMessage)
            .where(
                *target,
                MailMessage.validity == cursor.validity,
                MailMessage.category == "request",
                MailMessage.sender.regexp_match(r"\S"),
                or_(
                    MailMessage.status == NO_OFFER_STATUS,
                    and_(MailMessage.status == "cancelled", MailMessage.review_text.is_not(None)),
                ),
                self.context.unanswered(),
            )
            .with_for_update()
            .execution_options(populate_existing=True),
        )
        if row is None:
            if await self.context.session.scalar(select(MailMessage.status).where(*target)) is None:
                raise EntityNotFound("Заявка не найдена")
            raise StateConflict("Выбор недоступен. Проверьте статус заявки и ответа.")
        return row

    @staticmethod
    def _schedule_choice(row: MailMessage) -> None:
        """Начинает попытку без удаления прежней выдачи и адресатов.

        :param row: Строка выборки.
        """
        row.review_text = row.review_text or row.processing_error
        row.processing_error = None
        row.status = "pending_processing"
        row.processing_claim = None
        row.processing_stage = None
        row.processing_started_at = row.processing_finished_at = None
        row.incoming_references = row.incoming_references or ""
        row.updated_at = func.now()

    async def select_listing(self, message_id: str, url: str) -> None:
        """Поддерживает прежнее подтверждение одной ссылки без замены готового черновика.

        :param message_id: Идентификатор сообщения.
        :param url: Адрес ресурса.
        :raises StateConflict: КП уже готово или ссылка недопустима для этой заявки.
        """
        async with self.context.session.begin():
            row = await self._lock_review(message_id)
            if row.manual_batch:
                raise StateConflict("По заявке уже подготовлено КП. Обновите историю.")
            urls = row.review_urls
            if urls is None:
                urls = legacy_review_urls(row.review_text or row.processing_error or "")
            if url not in urls:
                raise StateConflict("Объявления нет среди просмотренных по этой заявке.")
            try:
                _, canonical = resolve_link(url)
            except InvalidListing as exc:
                raise StateConflict("Ссылка не ведёт на поддерживаемую карточку.") from exc
            row.review_urls = urls
            row.selected_listing_url = canonical
            self._schedule_choice(row)

    async def preview_listings(self, message_id: str, picks: list[ListingPick]) -> None:
        """Заказывает расчёт выбранных вариантов без разрешения на отправку.

        :param message_id: Идентификатор сообщения.
        :param picks: Выбранные оператором объявления.
        """
        async with self.context.session.begin():
            row = await self._lock_review(message_id)
            groups = review_groups(
                row.review_groups,
                row.review_text or row.processing_error or "",
                row.review_urls,
                row.request_text or "",
            )
            batch = groups.select(picks)
            row.manual_batch = batch.model_dump_json()
            row.manual_pdfs = None
            row.selected_listing_url = None
            self._schedule_choice(row)

    async def save_preview(
        self,
        claim: ClaimedMail,
        batch: OfferBatch,
        documents: list[bytes],
    ) -> None:
        """Фиксирует все расчёты и PDF одним обновлением без создания исходящего письма.

        :param claim: Захваченное письмо с токеном обработки.
        :param batch: Партия для совместной обработки.
        :param documents: PDF в порядке позиций заявки.
        :raises StateConflict: Состав КП изменился при подготовке.
        """
        if len(documents) != len(batch.picks) or len(documents) != len(batch.prices):
            raise StateConflict("Состав КП изменился при подготовке.")
        async with self.context.session.begin():
            await self.context.session.execute(
                self.context.processing_update(claim).values(
                    status=NO_OFFER_STATUS,
                    processing_claim=None,
                    processing_stage=None,
                    manual_batch=batch.model_dump_json(),
                    manual_pdfs=documents,
                    updated_at=func.now(),
                    **finish_timing(),
                ),
            )

    async def confirm_preview(self, message_id: str, preview_id: UUID) -> None:
        """Разрешает отправить только текущую версию подготовленных файлов и только один раз.

        :param message_id: Идентификатор сообщения.
        :param preview_id: Идентификатор подтверждаемого предпросмотра.
        :raises StateConflict: Нет готового КП или расчёт изменился после предпросмотра.
        """
        async with self.context.session.begin():
            row = await self._lock_review(message_id)
            if not row.manual_batch or not row.manual_pdfs or row.status != NO_OFFER_STATUS:
                raise StateConflict("Нет готового КП для отправки.")
            batch = OfferBatch.model_validate_json(row.manual_batch)
            if batch.id != preview_id or len(batch.prices) != len(row.manual_pdfs):
                raise StateConflict("Расчёт изменился. Обновите историю и проверьте цены.")
            self._schedule_choice(row)

    async def retry_failed_request(self, message_id: str) -> MailRetryResult:
        """Повторяет поиск или прерванную классификацию, не подтверждая тип письма за оператора.

        :param message_id: Идентификатор сообщения.
        :returns: Статус повторной обработки.
        """
        async with self.context.session.begin():
            cursor = await self.context.session.get(MailCursor, self.context.mailbox)
            if cursor is None or cursor.validity is None:
                return MailRetryResult.MAILBOX_UNAVAILABLE

            updated_id = await self.context.session.scalar(
                update(MailMessage)
                .where(
                    MailMessage.mailbox == self.context.mailbox,
                    MailMessage.message_id == message_id,
                    MailMessage.validity == cursor.validity,
                    or_(
                        and_(
                            MailMessage.category == "request",
                            MailMessage.status.in_(("failed_or_delivery_unknown", NO_OFFER_STATUS)),
                        ),
                        and_(
                            MailMessage.status == "failed_or_delivery_unknown",
                            MailMessage.category.is_(None),
                            MailMessage.processing_stage == OfferStage.CLASSIFYING,
                            MailMessage.processing_error != "",
                            MailMessage.search_started_at.is_(None),
                            MailMessage.sender.regexp_match(r"\S"),
                        ),
                    ),
                    MailMessage.request_text.regexp_match(r"\S"),
                    self.context.unanswered(),
                )
                .values(**pending_request())
                .returning(MailMessage.message_id)
            )
            if updated_id is not None:
                return MailRetryResult.QUEUED

            existing = await self.context.session.get(
                MailMessage, (self.context.mailbox, message_id)
            )
            if existing is None:
                return MailRetryResult.NOT_FOUND
            if existing.validity != cursor.validity:
                return MailRetryResult.MAILBOX_CHANGED
            return MailRetryResult.NOT_RETRYABLE
