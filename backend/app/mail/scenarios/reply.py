"""Формирование ответа и уведомления о ручном поиске."""

import asyncio
import logging
from email import policy
from html import escape

import httpx

from app.core.config import Settings
from app.documents.pdf import combine_offers
from app.infra.telegram import TelegramBot, TelegramUnavailable, telegram_target
from app.mail.models import NO_OFFER_STATUS
from app.mail.offers import VehicleResult, offer_comparison, reply_text, search_summary
from app.mail.review import ReviewGroup, ReviewGroups
from app.mail.store import ClaimedMail, MailStore
from app.services.mailbox import (
    IncomingMail,
    Mailbox,
)
from app.services.offer_progress import OfferStage
from app.services.offer_workflow import PreparedOffer

log = logging.getLogger("app.mail.worker")


async def _notify_manual_search(
    settings: Settings,
    message: IncomingMail,
    summary: str,
) -> None:
    """Сообщает в служебный Telegram-чат о заявке без подходящего предложения."""
    token = settings.telegram_bot_token.get_secret_value()
    chat_id = settings.telegram_manual_search_chat_id
    if not token or not chat_id:
        log.info("Telegram manual-search notification is not configured")
        return
    if telegram_target(chat_id) == telegram_target(settings.telegram_reports_chat_id):
        return
    text = (
        "<b>Нужен ручной поиск автомобиля</b>\n"
        f"Заявка: {escape(message.subject or '(без темы)')}\n\n"
        f"{escape(summary)}\n\n"
        "Подходящего автомобиля в наличии не нашлось. Проверьте вручную."
    )
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await TelegramBot(client, settings.telegram_bot_token).send(chat_id, text)
    except TelegramUnavailable:
        log.warning("Telegram manual-search notification failed for UID %s", message.uid)


async def queue_offers(
    store: MailStore,
    mailbox: Mailbox,
    claim: ClaimedMail,
    results: list[VehicleResult],
) -> None:
    """Ставит в очередь один ответ со всеми готовыми КП и сохраняет их в истории."""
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
    store: MailStore,
    mailbox: Mailbox,
    claim: ClaimedMail,
    settings: Settings,
    results: list[VehicleResult],
) -> None:
    """Отправляет готовые КП даже при частичном отказе и не создаёт пустого ответа."""
    for result in results:
        if result.offer is None and not result.failed:
            await _notify_manual_search(
                settings,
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
