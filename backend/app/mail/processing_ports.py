"""Операции почтовых сценариев над захваченным письмом и очередью ответов."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Protocol

from app.domain.offer_calculation import OfferCalculation
from app.domain.seller_type import SellerType
from app.mail.messages import ClaimedMail, DueMail, OutgoingMail
from app.mail.review import OfferBatch, ReviewGroups
from app.mail.search_parameters import VehicleParameters
from app.offers.progress import OfferComparison, OfferStage, ProviderProgress, ProviderResults


class ProcessingStore(Protocol):
    """Фиксирует результат только для действующего захвата."""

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
        ...

    async def set_category(self, claim: ClaimedMail, category: str) -> None:
        """Сохраняет категорию обращения действующего захвата.

        :param claim: Захваченное письмо с токеном обработки.
        :param category: Категория обращения.
        """
        ...

    async def save_parameters(
        self,
        claim: ClaimedMail,
        parameters: list[VehicleParameters | None],
    ) -> None:
        """Заменяет параметры только текущей попытки до начала поиска на площадках.

        :param claim: Захваченное письмо с токеном обработки.
        :param parameters: Параметры заявки.
        """
        ...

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
        ...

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
        ...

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
        ...


class DeliveryStore(Protocol):
    """Управляет отправкой и восстановлением без повторной доставки."""

    async def due_outgoing(self) -> Sequence[DueMail]:
        """Возвращает готовые к отправке или сверке письма в порядке очереди.

        :returns: Письма с наступившим сроком отправки.
        """
        ...

    async def claim_outgoing(self, message_id: str) -> OutgoingMail | None:
        """Захватывает письмо для SMTP или проверки, не удерживая блокировку на время сети.

        :param message_id: Идентификатор сообщения.
        :returns: Захваченное письмо для отправки, если есть, иначе None.
        """
        ...

    async def reserve_resend(self, message_id: str) -> bool:
        """Фиксирует единственный повтор до вызова SMTP, в том числе на случай перезапуска.

        :param message_id: Идентификатор сообщения.
        :returns: True, если повторная отправка зарезервирована.
        """
        ...

    async def retry_outgoing(self, entry: OutgoingMail, delay: int) -> None:
        """Откладывает отправку на delay секунд, сохраняя требование сверки после обрыва.

        :param entry: Захваченный ответ для отправки.
        :param delay: Задержка до повтора в секундах.
        """
        ...

    async def unknown_outgoing(self, message_id: str, *, manual_reason: str | None = None) -> None:
        """Откладывает сверку на время индексации IMAP либо останавливает автоповтор.

        :param message_id: Идентификатор сообщения.
        :param manual_reason: Причина передачи оператору.
        """
        ...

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
        ...

    async def delete_flag(self, validity: int, uid: int) -> None:
        """Удаляет отложенный флаг после успешной установки.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :param uid: Номер письма в текущем поколении ящика.
        """
        ...

    async def delete_copy(self, message_id: str) -> None:
        """Удаляет отложенную копию после сохранения в папке отправленных.

        :param message_id: Идентификатор сообщения.
        """
        ...
