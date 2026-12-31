"""Захват и завершение обработки одной заявки."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnElement

from app.domain.mail_thread import EmailSearchRequest
from app.domain.offer_calculation import OfferCalculation
from app.domain.seller_type import SellerType
from app.infra.mail.context import (
    ClaimedMail,
    MailContext,
    finish_timing,
    ignored_fields,
    search_end,
)
from app.infra.models import (
    MailMessage,
    MailPendingOutgoing,
)
from app.mail.models import NO_OFFER_STATUS
from app.mail.reports import ReportRow
from app.mail.review import OfferBatch, ReviewGroups
from app.mail.search_parameters import VehicleParameters
from app.offers.progress import (
    OfferComparison,
    OfferStage,
    ProviderProgress,
    ProviderResults,
)
from app.services.mailbox import IncomingMail

type TimestampExpression = ColumnElement[datetime] | ColumnElement[datetime | None]
type CompletionValue = (
    str
    | list[str]
    | bool
    | OfferComparison
    | TimestampExpression
    | InstrumentedAttribute[str | None]
    | None
)


@dataclass(frozen=True)
class MailProcessingRepository:
    """Захват и завершение обработки одной заявки.

    :ivar context: Сессия и настройки обработки почты.
    """

    context: MailContext

    async def claim_message(self, validity: int) -> ClaimedMail | None:
        """Захватывает одно ожидающее письмо с пропуском занятых строк.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :returns: Письмо с токеном захвата, если есть, иначе None.
        """
        async with self.context.session.begin():
            row = await self.context.session.scalar(
                select(MailMessage)
                .where(
                    MailMessage.mailbox == self.context.mailbox,
                    MailMessage.validity == validity,
                    MailMessage.status == "pending_processing",
                )
                .order_by(MailMessage.uid, MailMessage.message_id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if row is None:
                return None
            token = uuid4()
            row.status = "processing"
            row.processing_claim = token
            confirmed = row.category == "request"
            row.processing_stage = (
                OfferStage.EXTRACTING_REQUEST if confirmed else OfferStage.CLASSIFYING
            )
            if row.selected_listing_url or row.manual_batch:
                row.processing_stage = OfferStage.LOADING_LISTINGS
            if row.manual_pdfs:
                row.processing_stage = OfferStage.PREPARING_REPLY
            row.processing_started_at = func.now()
            row.updated_at = func.now()
            message = IncomingMail(
                uid=row.uid,
                sender=row.sender or "",
                subject=row.subject or "",
                message_id=row.message_id,
                text=row.request_text or "",
                automated=bool(row.incoming_automated),
                parse_error=bool(row.incoming_parse_error),
                references=row.incoming_references or "",
                participants=tuple(row.incoming_participants or ()),
                received_at=row.received_at,
            )
            return ClaimedMail(
                message,
                validity,
                token,
                confirmed_request=confirmed,
                selected_listing_url=row.selected_listing_url,
                batch=(
                    OfferBatch.model_validate_json(row.manual_batch) if row.manual_batch else None
                ),
                documents=tuple(row.manual_pdfs or ()),
            )

    async def set_category(self, claim: ClaimedMail, category: str) -> None:
        """Сохраняет категорию обращения действующего захвата.

        :param claim: Захваченное письмо с токеном обработки.
        :param category: Категория обращения.
        """
        async with self.context.session.begin():
            await self.context.session.execute(
                self.context.processing_update(claim).values(
                    category=category, updated_at=func.now()
                )
            )

    async def save_parameters(
        self,
        claim: ClaimedMail,
        parameters: list[VehicleParameters | None],
    ) -> None:
        """Заменяет параметры только текущей попытки до начала поиска на площадках.

        :param claim: Захваченное письмо с токеном обработки.
        :param parameters: Параметры заявки.
        """
        async with self.context.session.begin():
            await self.context.session.execute(
                self.context.processing_update(claim).values(extracted_parameters=parameters),
            )

    async def set_progress(
        self,
        claim: ClaimedMail,
        stage: OfferStage,
        providers: ProviderProgress | None = None,
        search_results: ProviderResults | None = None,
        *,
        next_vehicle: bool = False,
    ) -> None:
        """Сохраняет этап обработки и статусы площадок.

        :param claim: Захваченное письмо с токеном обработки.
        :param stage: Этап обработки заявки.
        :param providers: Площадки текущего поиска.
        :param search_results: Результаты поиска по площадкам.
        :param next_vehicle: Начинается ли поиск следующей позиции.
        """
        values: dict[
            str, OfferStage | ProviderProgress | ProviderResults | TimestampExpression | None
        ] = {"processing_stage": stage, "updated_at": func.now()}
        if stage == OfferStage.EXTRACTING_REQUEST:
            values["extracted_parameters"] = None
        if providers is not None:
            values["search_providers"] = providers
        if search_results is not None:
            values["search_results"] = search_results
        if stage == OfferStage.SEARCHING:
            values["search_started_at"] = func.coalesce(MailMessage.search_started_at, func.now())
            if next_vehicle:
                values["search_finished_at"] = None
        if stage in (OfferStage.PREPARING_PHOTOS, OfferStage.PREPARING_REPLY):
            values["search_finished_at"] = search_end()
        async with self.context.session.begin():
            await self.context.session.execute(
                self.context.processing_update(claim).values(**values)
            )

    async def finish_message(
        self,
        claim: ClaimedMail,
        status: str,
        *,
        processing_error: str | None = None,
        search_summary: str = "",
        notification_reason: str | None = None,
        review_urls: list[str] | None = None,
        groups: ReviewGroups | None = None,
        comparison: OfferComparison | None = None,
    ) -> None:
        """Завершает обработку письма, сохраняя статус и уведомление при необходимости.

        :param claim: Захваченное письмо с токеном обработки.
        :param status: Состояние обработки.
        :param processing_error: Описание ошибки обработки.
        :param search_summary: Сводка результатов подбора.
        :param notification_reason: Причина для уведомления.
        :param review_urls: Ссылки для ручного выбора.
        :param groups: Группы результатов.
        :param comparison: Сравнение рассмотренных объявлений.
        """
        async with self.context.session.begin():
            values: dict[str, CompletionValue] = {
                "status": status,
                "processing_error": processing_error,
                "search_summary": search_summary or None,
                "processing_claim": None,
                "incoming_references": None,
                "incoming_automated": None,
                "incoming_parse_error": None,
                "updated_at": func.now(),
                **finish_timing(),
            }
            if comparison is not None:
                values["comparison"] = comparison
            if review_urls is not None:
                values["review_urls"] = review_urls
            if groups is not None:
                values["review_groups"] = groups.model_dump_json()
            if (claim.selected_listing_url or claim.batch) and status == NO_OFFER_STATUS:
                values["processing_error"] = f"КП не отправлено. {processing_error}"
                values["search_summary"] = MailMessage.search_summary
                values["selected_listing_url"] = None
                values["manual_batch"] = None
                values["manual_pdfs"] = None
            if status == "ignored_other":
                values.update(ignored_fields(claim.message))
            elif status == "classification_uncertain":
                values["incoming_references"] = claim.message.references
            result = await self.context.session.execute(
                self.context.processing_update(claim)
                .values(**values)
                .returning(MailMessage.search_providers),
            )
            updated = result.one_or_none()
            if updated is None:
                return
            if status in (NO_OFFER_STATUS, "failed_or_delivery_unknown"):
                message = claim.message
                self.context._notify(
                    ReportRow(
                        message.uid,
                        message.subject,
                        status,
                        search_providers=updated[0],
                        search_summary=search_summary,
                        manager_email=EmailSearchRequest(
                            message.subject, message.text
                        ).manager_email(),
                    ),
                    reason=notification_reason or processing_error,
                    sender=message.sender,
                )

    async def queue_reply(
        self,
        claim: ClaimedMail,
        raw: bytes,
        text: str,
        pdf: bytes | None,
        *,
        listing_url: str | None = None,
        vehicle: str | None = None,
        price_rub: Decimal | None = None,
        listing_price_rub: Decimal | None = None,
        listing_city: str | None = None,
        seller_type: SellerType | None = None,
        calculation: OfferCalculation | None = None,
        search_summary: str = "",
        comparison: OfferComparison | None = None,
    ) -> None:
        """Атомарно сохраняет ответ и исходящее письмо для отправки.

        :param claim: Захваченное письмо с токеном обработки.
        :param raw: Данные до разбора.
        :param text: Обрабатываемый текст.
        :param pdf: Содержимое PDF в байтах.
        :param listing_url: Ссылка на объявление.
        :param vehicle: Обозначение автомобиля.
        :param price_rub: Цена предложения в рублях.
        :param listing_price_rub: Цена объявления в рублях.
        :param listing_city: Город из объявления.
        :param seller_type: Категория продавца.
        :param calculation: Расчёт итоговой стоимости.
        :param search_summary: Сводка результатов подбора.
        :param comparison: Сравнение рассмотренных объявлений.
        """
        async with self.context.session.begin():
            if claim.batch or claim.selected_listing_url:
                comparison = await self._manual_comparison(claim, listing_url, price_rub)
            message_id = await self.context.session.scalar(
                self.context.processing_update(claim)
                .values(
                    status="queued",
                    comparison=comparison,
                    processing_error=None,
                    selected_listing_url=None,
                    review_urls=None,
                    review_text=None,
                    review_groups=None,
                    manual_batch=None,
                    manual_pdfs=None,
                    processing_claim=None,
                    incoming_references=None,
                    incoming_participants=None,
                    incoming_automated=None,
                    incoming_parse_error=None,
                    response_text=text,
                    response_has_pdf=pdf is not None,
                    response_pdf=pdf,
                    listing_url=listing_url,
                    offer_vehicle=vehicle,
                    offer_price_rub=calculation.total_rub if calculation else price_rub,
                    listing_price_rub=(
                        calculation.listing_price_rub if calculation else listing_price_rub
                    ),
                    markup_rub=calculation.markup_rub if calculation else None,
                    vat_status=calculation.vat_status if calculation else None,
                    applied_vat_rate=calculation.applied_vat_rate if calculation else None,
                    added_vat_rub=calculation.added_vat_rub if calculation else None,
                    listing_city=listing_city,
                    seller_type=seller_type,
                    search_summary=(
                        MailMessage.search_summary
                        if claim.selected_listing_url
                        else search_summary or None
                    ),
                    updated_at=func.now(),
                    **finish_timing(),
                )
                .returning(MailMessage.message_id)
            )
            if message_id is not None:
                self.context.session.add(
                    MailPendingOutgoing(
                        mailbox=self.context.mailbox,
                        message_id=message_id,
                        uid=claim.message.uid,
                        validity=claim.validity,
                        message=raw,
                        state="queued",
                    )
                )

    async def _manual_comparison(
        self,
        claim: ClaimedMail,
        listing_url: str | None,
        price_rub: Decimal | None,
    ) -> OfferComparison | None:
        """Отмечает подтверждённые вручную КП в сохранённой выдаче той же заявки.

        :param claim: Захваченное письмо с токеном обработки.
        :param listing_url: Ссылка на объявление.
        :param price_rub: Цена предложения в рублях.
        :returns: Сравнение предложений, если есть, иначе None.
        """
        snapshot = await self.context.session.scalar(
            select(MailMessage.comparison).where(
                *self.context.message_filter(MailMessage, claim.message.message_id),
                MailMessage.processing_claim == claim.token,
            ),
        )
        if not snapshot:
            return None
        prices = {listing_url: price_rub} if listing_url else {}
        if claim.batch:
            prices.update(
                (pick.url, price.calculation.total_rub)
                for pick, price in zip(claim.batch.picks, claim.batch.prices, strict=True)
            )
        for item in snapshot["listings"]:
            url = item["url"]
            if url and url in prices:
                item["selected"] = True
                item["reason"] = None
                if prices[url] is not None:
                    item["offer_rub"] = str(prices[url])
        return snapshot
