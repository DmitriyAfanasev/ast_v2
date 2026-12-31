"""Совместимый интерфейс транзакционных операций почтового ящика."""

from collections.abc import Sequence
from decimal import Decimal
from uuid import UUID

from sqlalchemy.engine import RowMapping

from app.domain.offer_calculation import OfferCalculation
from app.domain.seller_type import SellerType
from app.infra.mail.context import DELIVERY_UNKNOWN as DELIVERY_UNKNOWN
from app.infra.mail.context import SENT_CHECK_DELAY as SENT_CHECK_DELAY
from app.infra.mail.context import MailContext
from app.infra.mail.cursor import MailCursorRepository
from app.infra.mail.flags import MailFlagsRepository
from app.infra.mail.inbox import MailInboxRepository
from app.infra.mail.outgoing import MailOutgoingRepository
from app.infra.mail.processing import MailProcessingRepository
from app.infra.mail.recovery import MailRecoveryRepository
from app.infra.mail.review import MailReviewRepository
from app.mail.messages import ClaimedMail as ClaimedMail
from app.mail.messages import DueMail, IncomingMail
from app.mail.messages import OutgoingMail as OutgoingMail
from app.mail.models import MailDecision, MailRetryResult
from app.mail.reports import feedback_notification as feedback_notification
from app.mail.review import ListingPick, OfferBatch, ReviewGroups
from app.mail.search_parameters import VehicleParameters
from app.offers.progress import (
    OfferComparison,
    OfferStage,
    ProviderProgress,
    ProviderResults,
)


class MailStore(MailContext):
    """Делегирует операции одной сессии, оставляя транзакции внутри репозиториев."""

    async def ingest(self, validity: int, messages: Sequence[IncomingMail]) -> None:
        """Сохраняет новые письма и сдвигает курсор в одной транзакции.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :param messages: Сообщения в порядке обработки.
        """
        await MailInboxRepository(self).ingest(validity, messages)

    async def missing_uids(self, validity: int, before: int | None) -> list[int]:
        """Читает до 20 UID для восстановления, начиная с последних писем.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :param before: Верхняя граница предыдущей страницы.
        :returns: UID отсутствующих писем.
        """
        return await MailInboxRepository(self).missing_uids(validity, before)

    async def restore_ignored(self, validity: int, messages: Sequence[IncomingMail]) -> None:
        """Восстанавливает совпавшие UID и Message-ID без изменения очереди и курсора.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :param messages: Сообщения в порядке обработки.
        """
        await MailInboxRepository(self).restore_ignored(validity, messages)

    async def ensure_cursor(self) -> None:
        """Создаёт отсутствующий курсор ящика без изменения существующего."""
        await MailCursorRepository(self).ensure_cursor()

    async def cursor(self) -> tuple[int | None, int | None]:
        """Возвращает UIDVALIDITY и последний обработанный UID.

        :returns: Поколение ящика и последний UID или None для неизвестных значений.
        """
        return await MailCursorRepository(self).cursor()

    async def initialize_cursor(self, validity: int, uid: int) -> None:
        """Запоминает начальное поколение и UID пустого ящика.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :param uid: Номер письма в текущем поколении ящика.
        """
        await MailCursorRepository(self).initialize_cursor(validity, uid)

    async def cancel_request(self, message_id: str) -> None:
        """Атомарно отзывает захват до отправки и сохраняет историю при повторной отмене.

        :param message_id: Идентификатор сообщения.
        """
        await MailReviewRepository(self).cancel_request(message_id)

    async def is_cancelled(self, message_id: str) -> bool:
        """Читает признак отмены в отдельной короткой транзакции воркера.

        :param message_id: Идентификатор сообщения.
        :returns: True, если поступила отмена.
        """
        return await MailReviewRepository(self).is_cancelled(message_id)

    async def decide(self, message_id: str, category: MailDecision) -> None:
        """Атомарно подтверждает тип письма или возвращает пропущенное в очередь один раз.

        :param message_id: Идентификатор сообщения.
        :param category: Категория обращения.
        """
        await MailReviewRepository(self).decide(message_id, category)

    async def select_listing(self, message_id: str, url: str) -> None:
        """Поддерживает прежнее подтверждение одной ссылки без замены готового черновика.

        :param message_id: Идентификатор сообщения.
        :param url: Адрес ресурса.
        """
        await MailReviewRepository(self).select_listing(message_id, url)

    async def preview_listings(self, message_id: str, picks: list[ListingPick]) -> None:
        """Заказывает расчёт выбранных вариантов без разрешения на отправку.

        :param message_id: Идентификатор сообщения.
        :param picks: Выбранные оператором объявления.
        """
        await MailReviewRepository(self).preview_listings(message_id, picks)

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
        """
        await MailReviewRepository(self).save_preview(claim, batch, documents)

    async def confirm_preview(self, message_id: str, preview_id: UUID) -> None:
        """Разрешает отправить только текущую версию подготовленных файлов и только один раз.

        :param message_id: Идентификатор сообщения.
        :param preview_id: Идентификатор подтверждаемого предпросмотра.
        """
        await MailReviewRepository(self).confirm_preview(message_id, preview_id)

    async def retry_failed_request(self, message_id: str) -> MailRetryResult:
        """Повторяет поиск или прерванную классификацию, не подтверждая тип письма за оператора.

        :param message_id: Идентификатор сообщения.
        :returns: Статус повторной обработки.
        """
        return await MailReviewRepository(self).retry_failed_request(message_id)

    async def claim_message(self, validity: int) -> ClaimedMail | None:
        """Захватывает одно ожидающее письмо с пропуском занятых строк.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :returns: Письмо с токеном захвата, если есть, иначе None.
        """
        return await MailProcessingRepository(self).claim_message(validity)

    async def set_category(self, claim: ClaimedMail, category: str) -> None:
        """Сохраняет категорию обращения действующего захвата.

        :param claim: Захваченное письмо с токеном обработки.
        :param category: Категория обращения.
        """
        await MailProcessingRepository(self).set_category(claim, category)

    async def save_parameters(
        self,
        claim: ClaimedMail,
        parameters: list[VehicleParameters | None],
    ) -> None:
        """Заменяет параметры только текущей попытки до начала поиска на площадках.

        :param claim: Захваченное письмо с токеном обработки.
        :param parameters: Параметры заявки.
        """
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
        """Сохраняет этап обработки и статусы площадок.

        :param claim: Захваченное письмо с токеном обработки.
        :param stage: Этап обработки заявки.
        :param providers: Площадки текущего поиска.
        :param search_results: Результаты поиска по площадкам.
        :param next_vehicle: Начинается ли поиск следующей позиции.
        """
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
        """Возвращает прерванные заявки в очередь или помечает требующими проверки.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        """
        await MailRecoveryRepository(self).recover_processing(validity)

    async def recover_sending(self) -> None:
        """Помечает прерванные отправки как результаты с неизвестным статусом."""
        await MailRecoveryRepository(self).recover_sending()

    async def due_outgoing(self) -> Sequence[DueMail]:
        """Возвращает готовые к отправке или сверке письма в порядке очереди.

        :returns: Письма с наступившим сроком отправки.
        """
        return await MailOutgoingRepository(self).due_outgoing()

    async def claim_outgoing(self, message_id: str) -> OutgoingMail | None:
        """Захватывает письмо для SMTP или проверки, не удерживая блокировку на время сети.

        :param message_id: Идентификатор сообщения.
        :returns: Захваченное письмо для отправки, если есть, иначе None.
        """
        return await MailOutgoingRepository(self).claim_outgoing(message_id)

    async def reserve_resend(self, message_id: str) -> bool:
        """Фиксирует единственный повтор до вызова SMTP, в том числе на случай перезапуска.

        :param message_id: Идентификатор сообщения.
        :returns: True, если повторная отправка зарезервирована.
        """
        return await MailOutgoingRepository(self).reserve_resend(message_id)

    async def retry_outgoing(self, entry: OutgoingMail, delay: int) -> None:
        """Откладывает отправку на delay секунд, сохраняя требование сверки после обрыва.

        :param entry: Захваченный ответ для отправки.
        :param delay: Задержка до повтора в секундах.
        """
        await MailOutgoingRepository(self).retry_outgoing(entry, delay)

    async def unknown_outgoing(self, message_id: str, *, manual_reason: str | None = None) -> None:
        """Откладывает сверку на время индексации IMAP либо останавливает автоповтор.

        :param message_id: Идентификатор сообщения.
        :param manual_reason: Причина передачи оператору.
        """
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
        """Фиксирует отправку и прочтение, пропуская архивацию найденного в IMAP ответа.

        :param message_id: Идентификатор сообщения.
        :param uid: Номер письма в текущем поколении ящика.
        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :param outgoing_id: Идентификатор исходящего письма.
        :param raw: Данные до разбора.
        :param recipients: Адресаты письма.
        """
        await MailOutgoingRepository(self).sent_outgoing(
            message_id, uid, validity, outgoing_id, raw, recipients
        )

    async def pending_flags(self, validity: int) -> Sequence[RowMapping]:
        """Исключает старые флаги не-заявок и возвращает ожидающие прочтения UID.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :returns: Письма, ожидающие синхронизации.
        """
        return await MailFlagsRepository(self).pending_flags(validity)

    async def delete_flag(self, validity: int, uid: int) -> None:
        """Удаляет отложенный флаг после успешной установки.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :param uid: Номер письма в текущем поколении ящика.
        """
        await MailFlagsRepository(self).delete_flag(validity, uid)

    async def pending_copies(self) -> Sequence[RowMapping]:
        """Возвращает копии отправленных писем, ожидающие архивации.

        :returns: Письма, ожидающие синхронизации.
        """
        return await MailFlagsRepository(self).pending_copies()

    async def delete_copy(self, message_id: str) -> None:
        """Удаляет отложенную копию после сохранения в папке отправленных.

        :param message_id: Идентификатор сообщения.
        """
        await MailFlagsRepository(self).delete_copy(message_id)
