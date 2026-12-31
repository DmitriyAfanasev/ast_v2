"""Выбор сценария и завершение обработки одного письма."""

import asyncio
import logging
from enum import Enum, auto

from app.core.logging import log_context, measure_stage
from app.domain.mail_thread import EmailSearchRequest
from app.domain.seller_exclusions import NO_SELLER_EXCLUSIONS, SellerRules
from app.mail.messages import ClaimedMail
from app.mail.models import NO_OFFER_STATUS
from app.mail.offers import VehicleResult
from app.mail.processing_ports import ProcessingStore
from app.mail.scenarios.classify import needs_offer
from app.mail.scenarios.dependencies import MailProcessing
from app.mail.scenarios.reply import finish_search, queue_offers
from app.mail.scenarios.review import confirmed_results, prepare_choice, prepare_preview
from app.mail.scenarios.search import search_vehicles
from app.mail.search_parameters import extracted_parameters
from app.offers.diagnostics.report import OfferDiagnostics
from app.offers.progress import OfferStage
from app.offers.search.contracts import OfferPreparationError
from app.quotes.models import QuoteError
from app.services.mailbox import Mailbox
from app.services.offer_workflow import request_extractor

log = logging.getLogger("app.mail.worker")


class MessageMode(Enum):
    """Определяет действие по сохранённому заданию.

    :cvar CONFIRMED: Подтверждённое решение.
    :cvar PREVIEW: Предварительный просмотр.
    :cvar SELECTED: Выбранный вариант.
    :cvar SEARCH: Этап поиска.
    """

    CONFIRMED = auto()
    PREVIEW = auto()
    SELECTED = auto()
    SEARCH = auto()


def message_mode(claim: ClaimedMail) -> MessageMode:
    """Отдаёт приоритет подтверждённому пакету, затем предпросмотру и ручному выбору.

    :param claim: Захваченное письмо с токеном обработки.
    :returns: Режим обработки письма.
    """
    if claim.batch:
        return MessageMode.CONFIRMED if claim.documents else MessageMode.PREVIEW
    return MessageMode.SELECTED if claim.selected_listing_url else MessageMode.SEARCH


async def process_message(
    store: ProcessingStore,
    mailbox: Mailbox,
    claim: ClaimedMail,
    processing: MailProcessing,
) -> None:
    """Классифицирует письмо один раз и выполняет подбор по каждой позиции по порядку.

    :param store: Хранилище состояния почтового ящика.
    :param mailbox: Почтовый ящик для операции.
    :param claim: Захваченное письмо с токеном обработки.
    :param processing: Зависимости обработки почтовой заявки.
    """
    message = claim.message
    settings = processing.settings
    failure_reason = "Не удалось определить тип обращения."
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settings.offer_search_timeout_seconds
    with log_context(mail_uid=message.uid):
        try:
            async with asyncio.timeout_at(deadline):
                with measure_stage(log, "classification"):
                    if not await needs_offer(store, claim, processing):
                        return
                failure_reason = "Не удалось обработать заявку и подготовить КП."
                mode = message_mode(claim)
                if mode is MessageMode.CONFIRMED and claim.batch:
                    confirmed = confirmed_results(claim.batch, claim.documents)
                    await queue_offers(store, mailbox, claim, confirmed)
                    return
                excluded_sellers = (
                    SellerRules.from_entries(await processing.seller_exclusions.list())
                    if processing.seller_exclusions is not None
                    else NO_SELLER_EXCLUSIONS
                )
                if mode is MessageMode.PREVIEW and claim.batch:
                    await prepare_preview(store, claim, processing, excluded_sellers, claim.batch)
                    return
                if mode is MessageMode.SELECTED and claim.selected_listing_url:
                    offer = await prepare_choice(
                        store,
                        claim,
                        processing,
                        excluded_sellers,
                        claim.selected_listing_url,
                    )
                    choice = VehicleResult(offer.vehicle or "Автомобиль", OfferDiagnostics(), offer)
                    failure_reason = "Не удалось подготовить ответ к отправке."
                    await queue_offers(store, mailbox, claim, [choice])
                    return
                await store.set_progress(claim, OfferStage.EXTRACTING_REQUEST)
                with measure_stage(log, "extraction"):
                    requests = await request_extractor(
                        settings,
                        processing.result_cache,
                        processing.adapters,
                    ).many(
                        EmailSearchRequest(
                            subject=message.subject,
                            body=message.text,
                            is_reply=bool(message.references.strip()),
                        ),
                    )
                await store.save_parameters(
                    claim,
                    [extracted_parameters(item) if item else None for item in requests],
                )
            results = await search_vehicles(
                store,
                claim,
                processing,
                requests,
                excluded_sellers,
                deadline,
            )
            failure_reason = "Не удалось подготовить ответ к отправке."
            await finish_search(store, mailbox, claim, processing.notify_manual_search, results)
            return
        except processing.storage_errors:
            # Восстановление после неопределённого коммита требует блокировки ящика.
            raise
        except (OfferPreparationError, QuoteError) as exc:
            failure_reason = str(exc)
            log.warning("Ошибка подготовки КП: %s", type(exc).__name__)
        except TimeoutError:
            failure_reason = "Превышено время обработки заявки."
            log.warning("Истёк срок обработки заявки")
        except Exception:
            log.exception("Mail processing failed")
        await store.finish_message(
            claim,
            NO_OFFER_STATUS
            if claim.selected_listing_url or claim.batch
            else "failed_or_delivery_unknown",
            processing_error=failure_reason,
            notification_reason=failure_reason,
        )
