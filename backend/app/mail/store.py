"""Совместимый интерфейс транзакционных операций почтового ящика."""

from collections.abc import Sequence
from decimal import Decimal
from uuid import UUID

from sqlalchemy.engine import RowMapping

from app.domain.offer_calculation import OfferCalculation
from app.domain.seller_type import SellerType
from app.infra.mail.context import DELIVERY_UNKNOWN as DELIVERY_UNKNOWN
from app.infra.mail.context import SENT_CHECK_DELAY as SENT_CHECK_DELAY
from app.infra.mail.context import ClaimedMail as ClaimedMail
from app.infra.mail.context import MailContext
from app.infra.mail.context import OutgoingMail as OutgoingMail
from app.infra.mail.cursor import MailCursorRepository
from app.infra.mail.flags import MailFlagsRepository
from app.infra.mail.inbox import MailInboxRepository
from app.infra.mail.outgoing import MailOutgoingRepository
from app.infra.mail.processing import MailProcessingRepository
from app.infra.mail.recovery import MailRecoveryRepository
from app.infra.mail.review import MailReviewRepository
from app.mail.models import MailDecision, MailRetryResult
from app.mail.reports import feedback_notification as feedback_notification
from app.mail.review import ListingPick, OfferBatch, ReviewGroups
from app.mail.search_parameters import VehicleParameters
from app.services.mailbox import IncomingMail
from app.services.offer_progress import (
    OfferComparison,
    OfferStage,
    ProviderProgress,
    ProviderResults,
)


class MailStore(MailContext):
    """Делегирует операции одной сессии, оставляя транзакции внутри репозиториев."""

    async def ingest(self, validity: int, messages: Sequence[IncomingMail]) -> None:
        """Сохраняет новые письма и сдвигает курсор в одной транзакции."""
        await MailInboxRepository(self).ingest(validity, messages)

    async def missing_uids(self, validity: int, before: int | None) -> list[int]:
        """Читает до 20 UID для восстановления, начиная с последних писем."""
        return await MailInboxRepository(self).missing_uids(validity, before)

    async def restore_ignored(self, validity: int, messages: Sequence[IncomingMail]) -> None:
        """Восстанавливает совпавшие UID и Message-ID без изменения очереди и курсора."""
        await MailInboxRepository(self).restore_ignored(validity, messages)

    async def ensure_cursor(self) -> None:
        """Создаёт отсутствующий курсор ящика без изменения существующего."""
        await MailCursorRepository(self).ensure_cursor()

    async def cursor(self) -> tuple[int | None, int | None]:
        """Возвращает UIDVALIDITY и последний обработанный UID."""
        return await MailCursorRepository(self).cursor()

    async def initialize_cursor(self, validity: int, uid: int) -> None:
        """Запоминает начальное поколение и UID пустого ящика."""
        await MailCursorRepository(self).initialize_cursor(validity, uid)

    async def cancel_request(self, message_id: str) -> None:
        """Атомарно отзывает захват до отправки и сохраняет историю при повторной отмене."""
        await MailReviewRepository(self).cancel_request(message_id)

    async def is_cancelled(self, message_id: str) -> bool:
        """Читает признак отмены в отдельной короткой транзакции воркера."""
        return await MailReviewRepository(self).is_cancelled(message_id)

    async def decide(self, message_id: str, category: MailDecision) -> None:
        """Атомарно подтверждает тип письма или возвращает пропущенное в очередь один раз."""
        await MailReviewRepository(self).decide(message_id, category)

    async def select_listing(self, message_id: str, url: str) -> None:
        """Поддерживает прежнее подтверждение одной ссылки без замены готового черновика."""
        await MailReviewRepository(self).select_listing(message_id, url)

    async def preview_listings(self, message_id: str, picks: list[ListingPick]) -> None:
        """Заказывает расчёт выбранных вариантов без разрешения на отправку."""
        await MailReviewRepository(self).preview_listings(message_id, picks)

    async def save_preview(
        self,
        claim: ClaimedMail,
        batch: OfferBatch,
        documents: list[bytes],
    ) -> None:
        """Фиксирует все расчёты и PDF одним обновлением без создания исходящего письма."""
        await MailReviewRepository(self).save_preview(claim, batch, documents)

    async def confirm_preview(self, message_id: str, preview_id: UUID) -> None:
        """Разрешает отправить только текущую версию подготовленных файлов и только один раз."""
        await MailReviewRepository(self).confirm_preview(message_id, preview_id)

    async def retry_failed_request(self, message_id: str) -> MailRetryResult:
        """Повторяет поиск или прерванную классификацию, не подтверждая тип письма за оператора."""
        return await MailReviewRepository(self).retry_failed_request(message_id)

    async def claim_message(self, validity: int) -> ClaimedMail | None:
        """Захватывает одно ожидающее письмо с пропуском занятых строк."""
        return await MailProcessingRepository(self).claim_message(validity)

    async def set_category(self, claim: ClaimedMail, category: str) -> None:
        """Сохраняет категорию обращения действующего захвата."""
        await MailProcessingRepository(self).set_category(claim, category)

    async def save_parameters(
        self,
        claim: ClaimedMail,
        parameters: list[VehicleParameters | None],
    ) -> None:
        """Заменяет параметры только текущей попытки до начала поиска на площадках."""
        await MailProcessingRepository(self).save_parameters(claim, parameters)

    async def set_progress(
        self,
        claim: ClaimedMail,
        stage: OfferStage,
        providers: ProviderProgress | None = None,
        search_results: ProviderResults | None = None,
        *,
        next_vehicle: bool = False,
    ) -> None:
        """Сохраняет этап обработки и статусы площадок."""
        await MailProcessingRepository(self).set_progress(
            claim, stage, providers, search_results, next_vehicle=next_vehicle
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
        """Завершает обработку письма, сохраняя статус и уведомление при необходимости."""
        await MailProcessingRepository(self).finish_message(
            claim,
            status,
            processing_error=processing_error,
            search_summary=search_summary,
            notification_reason=notification_reason,
            review_urls=review_urls,
            groups=groups,
            comparison=comparison,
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
        """Атомарно сохраняет ответ и исходящее письмо для отправки."""
        await MailProcessingRepository(self).queue_reply(
            claim,
            raw,
            text,
            pdf,
            listing_url=listing_url,
            vehicle=vehicle,
            price_rub=price_rub,
            listing_price_rub=listing_price_rub,
            listing_city=listing_city,
            seller_type=seller_type,
            calculation=calculation,
            search_summary=search_summary,
            comparison=comparison,
        )

    async def recover_processing(self, validity: int) -> None:
        """Возвращает прерванные заявки в очередь или помечает требующими проверки."""
        await MailRecoveryRepository(self).recover_processing(validity)

    async def recover_sending(self) -> None:
        """Помечает прерванные отправки как результаты с неизвестным статусом."""
        await MailRecoveryRepository(self).recover_sending()

    async def due_outgoing(self) -> Sequence[RowMapping]:
        """Возвращает готовые к отправке или сверке письма в порядке очереди."""
        return await MailOutgoingRepository(self).due_outgoing()

    async def claim_outgoing(self, message_id: str) -> OutgoingMail | None:
        """Захватывает письмо для SMTP или проверки, не удерживая блокировку на время сети."""
        return await MailOutgoingRepository(self).claim_outgoing(message_id)

    async def reserve_resend(self, message_id: str) -> bool:
        """Фиксирует единственный повтор до вызова SMTP, в том числе на случай перезапуска."""
        return await MailOutgoingRepository(self).reserve_resend(message_id)

    async def retry_outgoing(self, entry: OutgoingMail, delay: int) -> None:
        """Откладывает отправку на delay секунд, сохраняя требование сверки после обрыва."""
        await MailOutgoingRepository(self).retry_outgoing(entry, delay)

    async def unknown_outgoing(self, message_id: str, *, manual_reason: str | None = None) -> None:
        """Откладывает сверку на время индексации IMAP либо останавливает автоповтор."""
        await MailOutgoingRepository(self).unknown_outgoing(message_id, manual_reason=manual_reason)

    async def sent_outgoing(
        self,
        message_id: str,
        uid: int,
        validity: int,
        outgoing_id: str,
        raw: bytes | None,
        recipients: tuple[str, ...] = (),
    ) -> None:
        """Фиксирует отправку и прочтение, пропуская архивацию найденного в IMAP ответа."""
        await MailOutgoingRepository(self).sent_outgoing(
            message_id, uid, validity, outgoing_id, raw, recipients
        )

    async def pending_flags(self, validity: int) -> Sequence[RowMapping]:
        """Исключает старые флаги не-заявок и возвращает ожидающие прочтения UID."""
        return await MailFlagsRepository(self).pending_flags(validity)

    async def delete_flag(self, validity: int, uid: int) -> None:
        """Удаляет отложенный флаг после успешной установки."""
        await MailFlagsRepository(self).delete_flag(validity, uid)

    async def pending_copies(self) -> Sequence[RowMapping]:
        """Возвращает копии отправленных писем, ожидающие архивации."""
        return await MailFlagsRepository(self).pending_copies()

    async def delete_copy(self, message_id: str) -> None:
        """Удаляет отложенную копию после сохранения в папке отправленных."""
        await MailFlagsRepository(self).delete_copy(message_id)
