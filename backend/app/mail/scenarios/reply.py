"""Формирование ответа и уведомления о ручном поиске."""

import asyncio
from email import policy

from app.documents.pdf import combine_offers
from app.mail.messages import ClaimedMail
from app.mail.models import NO_OFFER_STATUS
from app.mail.offers import VehicleResult, offer_comparison, reply_text, search_summary
from app.mail.processing_ports import ProcessingStore
from app.mail.review import ReviewGroup, ReviewGroups
from app.mail.scenarios.dependencies import NotifyManualSearch
from app.offers.contracts import PreparedOffer
from app.offers.progress import OfferStage
from app.services.mailbox import Mailbox


async def queue_offers(
    store: ProcessingStore,
    mailbox: Mailbox,
    claim: ClaimedMail,
    results: list[VehicleResult],
) -> None:
    """Ставит в очередь один ответ со всеми готовыми КП и сохраняет их в истории.

    :param store: Хранилище состояния почтового ящика.
    :param mailbox: Почтовый ящик для операции.
    :param claim: Захваченное письмо с токеном обработки.
    :param results: Результаты обработки в исходном порядке.
    """
    await store.set_progress(claim, OfferStage.PREPARING_REPLY)
    offers = [result.offer for result in results if result.offer is not None]
    documents = [offer.pdf for offer in offers]
    body = reply_text(results)
    # Поля одной сделки не должны выдавать цену первого автомобиля за общую стоимость.
    if len(offers) == 1:
        archive = offers[0]
        outgoing = mailbox.build_reply(claim.message, body, archive.pdf)
    else:
        archive = PreparedOffer(
            pdf=await asyncio.to_thread(combine_offers, documents),
            listing_url=None,
            vehicle=", ".join(result.name for result in results if result.offer),
        )
        outgoing = mailbox.build_reply(claim.message, body, documents)
    part = outgoing.get_body(preferencelist=("plain",))
    await store.queue_reply(
        claim,
        outgoing.as_bytes(policy=policy.SMTP),
        part.get_content() if part else body,
        archive.pdf,
        listing_url=archive.listing_url,
        vehicle=archive.vehicle,
        price_rub=archive.price_rub,
        listing_price_rub=archive.listing_price_rub,
        listing_city=archive.listing_city,
        seller_type=archive.seller_type,
        calculation=archive.calculation,
        search_summary=search_summary(results),
        comparison=offer_comparison(results),
    )


async def finish_search(
    store: ProcessingStore,
    mailbox: Mailbox,
    claim: ClaimedMail,
    notify: NotifyManualSearch | None,
    results: list[VehicleResult],
) -> None:
    """Отправляет готовые КП даже при частичном отказе и не создаёт пустого ответа.

    :param store: Хранилище состояния почтового ящика.
    :param mailbox: Почтовый ящик для операции.
    :param claim: Захваченное письмо с токеном обработки.
    :param notify: Отправка уведомления.
    :param results: Результаты обработки в исходном порядке.
    """
    for result in results:
        if result.offer is None and not result.failed and notify is not None:
            await notify(
                claim.message,
                result.diagnostics.request_summary() or result.name,
            )
    if any(result.offer for result in results):
        await queue_offers(store, mailbox, claim, results)
        return
    failed = any(result.failed for result in results)
    details = []
    for result in results:
        summary = result.diagnostics.summary(result.reason)
        details.append(f"{result.name}\n{summary}" if len(results) > 1 else summary)
    await store.finish_message(
        claim,
        "failed_or_delivery_unknown" if failed else NO_OFFER_STATUS,
        processing_error="\n\n".join(details),
        review_urls=[url for result in results for url in result.diagnostics.review_urls()],
        groups=ReviewGroups(
            groups=[
                ReviewGroup(
                    name=result.name,
                    urls=result.diagnostics.review_urls(),
                    budget_rub=result.diagnostics.budget_rub,
                )
                for result in results
            ]
        ),
        search_summary=search_summary(results),
        comparison=offer_comparison(results),
        notification_reason="\n".join(
            dict.fromkeys(r.reason or "Поиск завершён без подходящих вариантов." for r in results),
        ),
    )
