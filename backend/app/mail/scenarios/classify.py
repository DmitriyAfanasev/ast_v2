"""Определение типа обращения."""

import logging

from app.llm.vehicle_request import MailKind, classify_mail
from app.mail.messages import ClaimedMail, IncomingMail
from app.mail.notifications import is_service_message
from app.mail.processing_ports import ProcessingStore
from app.mail.scenarios.dependencies import MailProcessing
from app.offers.ports import CompletionClient

log = logging.getLogger("app.mail.worker")


async def _classify_with_retry(message: IncomingMail, classifier: CompletionClient) -> MailKind:
    """Повторяет классификацию один раз после тайм-аута.

    :param message: Письмо с темой, текстом и ссылками на предыдущие сообщения.
    :param classifier: Клиент модели для обеих попыток классификации.
    :returns: Категория обращения или MailKind.UNCERTAIN после второго тайм-аута.
    """
    is_reply = bool(message.references.strip())
    try:
        return await classify_mail(message.subject, message.text, classifier, is_reply=is_reply)
    except TimeoutError:
        log.warning("Истёк срок классификации письма, повторяем один раз")
    try:
        return await classify_mail(message.subject, message.text, classifier, is_reply=is_reply)
    except TimeoutError:
        log.warning("Повторная классификация не завершилась в срок, нужна проверка")
        return MailKind.UNCERTAIN


async def needs_offer(
    store: ProcessingStore,
    claim: ClaimedMail,
    processing: MailProcessing,
) -> bool:
    """Классифицирует письмо и завершает обращения, не требующие поиска.

    :param store: Хранилище для записи категории и результата обработки.
    :param claim: Захваченное письмо с признаком подтверждения оператором.
    :param processing: Зависимости обработки, включая клиент классификации.
    :returns: True, если требуется подготовка КП. При False обработка уже завершена.
    """
    message = claim.message
    if message.parse_error:
        await store.set_category(claim, "uncertain")
        await store.finish_message(
            claim,
            "invalid_message",
            processing_error="Не удалось прочитать письмо.",
        )
        return False
    if is_service_message(message.sender, message.subject, message.automated):
        kind = MailKind.OTHER
    elif claim.confirmed_request:
        kind = MailKind.REQUEST
    else:
        kind = await _classify_with_retry(message, processing.classifier)
    if not claim.confirmed_request or kind != MailKind.REQUEST:
        await store.set_category(claim, kind.value)
    if kind != MailKind.REQUEST:
        status = "ignored_other" if kind == MailKind.OTHER else "classification_uncertain"
        await store.finish_message(
            claim,
            status,
            processing_error=(
                "Не удалось определить тип обращения." if kind == MailKind.UNCERTAIN else None
            ),
        )
        return False
    return True
