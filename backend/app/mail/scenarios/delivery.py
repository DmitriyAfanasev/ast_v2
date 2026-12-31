"""Отправка ответов и сверка неопределённой доставки."""

import asyncio
import imaplib
import logging
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses

from app.core.logging import log_context
from app.domain.errors import InvalidInput
from app.mail.messages import OutgoingMail
from app.mail.models import RESEND_UNCONFIRMED
from app.mail.processing_ports import DeliveryStore
from app.services.mailbox import (
    ImapReadError,
    Mailbox,
    PartialDeliveryError,
    RetryableSendError,
)

log = logging.getLogger("app.mail.worker")


MAX_TRANSIENT_RETRY_SECONDS = 300


def retry_delay(failures: int) -> int:
    """Рассчитывает задержку повторной попытки в секундах.

    :param failures: Число неудачных попыток.
    :returns: Задержка до повтора в секундах.
    """
    return min(30 * 2 ** min(failures - 1, 4), MAX_TRANSIENT_RETRY_SECONDS)


async def mark_processed_read(
    store: DeliveryStore,
    mailbox: Mailbox,
    uid: int,
    validity: int,
) -> bool:
    """Выставляет флаг прочтения и удаляет отложенное действие после успеха.

    :param store: Хранилище состояния почтового ящика.
    :param mailbox: Почтовый ящик для операции.
    :param uid: Номер письма в текущем поколении ящика.
    :param validity: Поколение ящика IMAP (UIDVALIDITY).
    :returns: True, если установлен флаг прочтения.
    """
    try:
        await asyncio.to_thread(mailbox.mark_read, uid, validity)
    except Exception:
        log.warning("Unable to mark processed mail UID %s as read; will retry", uid, exc_info=True)
        return False
    await store.delete_flag(validity, uid)
    return True


async def archive_reply(store: DeliveryStore, mailbox: Mailbox, outgoing: EmailMessage) -> bool:
    """Архивирует уже отправленный ответ с возможностью отдельного повтора.

    :param store: Хранилище состояния почтового ящика.
    :param mailbox: Почтовый ящик для операции.
    :param outgoing: Исходящее сообщение.
    :returns: True, если ответ архивирован.
    """
    try:
        await asyncio.to_thread(mailbox.archive_sent, outgoing)
    except Exception:
        log.warning(
            "Unable to save sent reply to Sent; will retry without resending", exc_info=True
        )
        return False
    await store.delete_copy(str(outgoing["Message-ID"]))
    return True


async def _reconcile_reply(
    store: DeliveryStore,
    mailbox: Mailbox,
    entry: OutgoingMail,
    outgoing_id: str,
    recipients: tuple[str, ...],
) -> bool:
    """Разрешает один повтор только после успешной сверки без найденного ответа.

    :param store: Хранилище состояния почтового ящика.
    :param mailbox: Почтовый ящик для операции.
    :param entry: Захваченный ответ для отправки.
    :param outgoing_id: Идентификатор исходящего письма.
    :param recipients: Адресаты письма.
    :returns: True, если состояние ответа согласовано.
    """
    try:
        found = await asyncio.to_thread(mailbox.has_sent_reply, outgoing_id, entry.message_id)
    except (ImapReadError, OSError, imaplib.IMAP4.error, ValueError):
        await store.unknown_outgoing(entry.message_id)
        log.warning("Не удалось проверить отправленные письма для UID %s, повторим", entry.uid)
        return False
    except Exception:
        await store.unknown_outgoing(entry.message_id)
        log.exception("Сбой сверки UID %s, отправка отложена", entry.uid)
        return False
    if found:
        await store.sent_outgoing(
            entry.message_id,
            entry.uid,
            entry.validity,
            outgoing_id,
            None,
            recipients,
        )
        log.info("В отправленных найден ответ на UID %s", entry.uid)
        await mark_processed_read(store, mailbox, entry.uid, entry.validity)
        return False
    if entry.resend_attempted:
        await store.unknown_outgoing(
            entry.message_id,
            manual_reason=RESEND_UNCONFIRMED,
        )
        log.error("Повторная отправка ответа на UID %s не подтверждена", entry.uid)
        return False
    if not await store.reserve_resend(entry.message_id):
        return False
    log.info("Ответ на UID %s не найден, повторяем отправку", entry.uid)
    return True


def _parse_reply(raw: bytes) -> tuple[EmailMessage, str, tuple[str, ...]]:
    """Получает письмо, обязательный Message-ID и адресатов для сверки доставки.

    :param raw: Данные до разбора.
    :returns: Разобранное письмо, адрес и участники переписки.
    :raises InvalidInput: Входные данные не прошли проверку.
    """
    parser = BytesParser(_class=EmailMessage, policy=policy.default)
    outgoing = parser.parsebytes(raw)
    if not outgoing["Message-ID"]:
        raise InvalidInput("Prepared mail has no Message-ID")
    outgoing_id = str(outgoing["Message-ID"])
    addresses = [str(value) for key in ("To", "Cc", "Bcc") for value in outgoing.get_all(key, [])]
    recipients = tuple(address for _, address in getaddresses(addresses) if address)
    return outgoing, outgoing_id, recipients


async def send_queued_replies(store: DeliveryStore, mailbox: Mailbox) -> None:
    """Отправляет готовые ответы, сверяя неизвестный результат с почтой до повтора.

    :param store: Хранилище состояния почтового ящика.
    :param mailbox: Почтовый ящик для операции.
    """
    for due in await store.due_outgoing():
        entry = await store.claim_outgoing(due["message_id"])
        if entry is None:
            continue
        message_id, uid, validity = entry.message_id, entry.uid, entry.validity
        with log_context(mail_uid=uid):
            try:
                outgoing, outgoing_id, recipients = _parse_reply(entry.message)
            except Exception:
                await store.unknown_outgoing(
                    message_id,
                    manual_reason="Не удалось прочитать ответ. Проверьте его вручную.",
                )
                log.exception("Повреждено исходящее письмо для UID %s", uid)
                continue
            if entry.check_sent and not await _reconcile_reply(
                store,
                mailbox,
                entry,
                outgoing_id,
                recipients,
            ):
                continue
            try:
                await asyncio.to_thread(mailbox.send_prepared, outgoing)
            except RetryableSendError:
                delay = retry_delay(entry.attempts + 1)
                await store.retry_outgoing(entry, delay)
                log.warning(
                    "SMTP unavailable before submission for UID %s; retry in %s seconds",
                    uid,
                    delay,
                )
                continue
            except PartialDeliveryError:
                await store.unknown_outgoing(
                    message_id,
                    manual_reason="SMTP принял письмо для части адресатов. Проверьте вручную.",
                )
                log.error("Частичная отправка ответа на UID %s, автоповтор отключён", uid)
                continue
            except OSError:
                await store.unknown_outgoing(message_id)
                log.warning("Нет подтверждения SMTP для UID %s, проверим отправленные письма", uid)
                continue
            except Exception:
                await store.unknown_outgoing(
                    message_id,
                    manual_reason="Ошибка отправки ответа. Проверьте доставку вручную.",
                )
                log.exception("Ошибка отправки ответа на UID %s", uid)
                continue
            await store.sent_outgoing(
                message_id,
                uid,
                validity,
                outgoing_id,
                entry.message,
                recipients,
            )
            await archive_reply(store, mailbox, outgoing)
            await mark_processed_read(store, mailbox, uid, validity)
