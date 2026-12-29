"""Почтовый воркер с PostgreSQL: очередь SMTP и история заявок."""

import asyncio
import imaplib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses
from functools import partial
from html import escape
from pathlib import Path
from time import monotonic

import httpx
from dishka import Provider, Scope, make_async_container, provide
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import OfferPricing, Settings
from app.core.logging import configure_logging, log_context
from app.documents.pdf import combine_offers
from app.domain.errors import InvalidInput, StateConflict
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_exclusions import SellerExclusions, SellerRules
from app.infra.container import ApplicationProvider
from app.infra.file_cache import managed_cache
from app.infra.followup_mailbox import ImapFollowupMailbox
from app.infra.listings import DirectListingProcessor
from app.infra.mail_followups import PostgresFollowups
from app.infra.telegram import TelegramBot, TelegramUnavailable, telegram_target
from app.llm.codex_cli import CodexClient, CompletionClient
from app.llm.leasing import EmailSearchRequest, MailKind, classify_mail, leasing_client
from app.llm.modification_catalog import CodexModificationCatalog
from app.mail.feedback import recover_feedback, send_feedback
from app.mail.followups import FollowupSender
from app.mail.models import NO_OFFER_STATUS, RESEND_UNCONFIRMED
from app.mail.notifications import is_service_message
from app.mail.offers import VehicleResult, offer_comparison, reply_text, search_summary
from app.mail.review import DraftPrice, OfferBatch, ReviewGroup, ReviewGroups
from app.mail.search_parameters import extracted_parameters
from app.mail.store import ClaimedMail, MailStore, OutgoingMail
from app.mail.telegram import TelegramReports
from app.providers.apify_avito import ApifyAvito
from app.providers.avito import AvitoProvider
from app.providers.browser_reference import BrowserReferenceSearch
from app.providers.registry import get_provider
from app.providers.trim_catalog import DromTrimCatalog
from app.quotes.models import QuoteError
from app.quotes.ports import Cache
from app.services.leasing_workflow import (
    NoPreparedOffer,
    PreparedOffer,
    mail_requests,
    prepare_offer,
    prepare_selected_offer,
)
from app.services.mailbox import (
    ImapReadError,
    IncomingMail,
    Mailbox,
    PartialDeliveryError,
    RetryableSendError,
)
from app.services.marketplace_search import OfferPreparationError, ProviderFactory
from app.services.modification_review import ModificationCatalog
from app.services.offer_diagnostics import OfferDiagnostics
from app.services.offer_location import ReadAvitoListing
from app.services.offer_progress import OfferStage, ProviderProgress
from app.services.reference_search import ReferenceSearch
from app.services.trim_review import TrimCatalog

log = logging.getLogger("app.mail.worker")
MAX_TRANSIENT_RETRY_SECONDS = 300
CANCELLATION_CHECK_SECONDS = 2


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


@dataclass(frozen=True)
class MailProcessing:
    """Общие для обработки писем параметры и клиент классификации."""

    settings: Settings
    pricing: OfferPricing
    classifier: CompletionClient
    seller_exclusions: SellerExclusions | None = None
    trim_catalog: TrimCatalog | None = None
    result_cache: Cache | None = None
    provider_factory: ProviderFactory | None = None
    read_avito: ReadAvitoListing | None = None
    modification_catalog: ModificationCatalog | None = None
    read_listing: Callable[[str], Awaitable[CarListing]] | None = None


class MailWorkerProvider(Provider):
    """Собирает зависимости IMAP, SMTP и обработки писем при запуске воркера."""

    @provide(scope=Scope.REQUEST)
    def followups(self, store: MailStore, mailbox: Mailbox) -> FollowupSender:
        """Использует ту же сессию и тот же ящик, что и при сверке входящих."""
        return FollowupSender(PostgresFollowups(store), ImapFollowupMailbox(mailbox))

    @provide(scope=Scope.APP)
    async def reports(
        self,
        settings: Settings,
        sessions: async_sessionmaker[AsyncSession],
    ) -> AsyncIterator[TelegramReports]:
        """Выделяет очереди Telegram свой HTTP-клиент и независимые сессии БД."""
        async with httpx.AsyncClient(timeout=10) as client:
            yield TelegramReports(
                sessions,
                TelegramBot(client, settings.telegram_bot_token),
                settings.mail_address.strip().casefold(),
                settings.telegram_reports_chat_id.strip()
                if settings.telegram_bot_token.get_secret_value()
                else "",
                settings.telegram_report_time,
                settings.telegram_report_timezone,
                settings.work_hours,
                call_reminders_enabled=settings.telegram_call_reminders_enabled,
                followups=settings.followups,
            )

    @provide(scope=Scope.APP)
    async def apify(self, settings: Settings) -> AsyncIterator[ApifyAvito]:
        """Закрывает пул Apify при остановке воркера, не делая запросов при создании."""
        async with httpx.AsyncClient(base_url=str(settings.apify_api_url)) as client:
            yield ApifyAvito(settings, client)

    @provide(scope=Scope.APP)
    async def avito(self, settings: Settings) -> AsyncIterator[AvitoProvider]:
        """Держит отдельный профиль почтового поиска до остановки воркера."""
        path = settings.avito_browser_profile_path
        mail_settings = settings.model_copy(
            update={"avito_browser_profile_path": path.with_name(path.name + "-mail")},
        )
        browser = AvitoProvider(mail_settings, listing_timeout=30)
        try:
            yield browser
        finally:
            await browser.aclose()

    @provide(scope=Scope.APP)
    def mailbox(self, settings: Settings) -> Mailbox:
        """Создаёт клиент почтового ящика с общими учётными данными."""
        return Mailbox.from_settings(settings)

    @provide(scope=Scope.APP)
    async def result_cache(self, settings: Settings) -> AsyncIterator[Cache]:
        """Хранит успешные результаты в постоянном томе документов."""
        async with managed_cache(Path(settings.storage_path) / ".result-cache") as cache:
            yield cache

    @provide(scope=Scope.APP)
    def reference_search(self, settings: Settings) -> ReferenceSearch:
        """Собирает браузерный источник публичных сведений о комплектациях."""
        engine = settings.reference_search_engine
        return BrowserReferenceSearch(
            engine="bing" if engine == "disabled" else engine,
            executable_path=settings.browser_executable_path or "/usr/bin/chromium",
        )

    @provide(scope=Scope.APP)
    def processing(
        self,
        settings: Settings,
        pricing: OfferPricing,
        seller_exclusions: SellerExclusions,
        result_cache: Cache,
        reference_search: ReferenceSearch,
        avito: AvitoProvider,
        apify: ApifyAvito,
    ) -> MailProcessing:
        """Загружает тарифы из окружения и готовит клиент классификации."""
        return MailProcessing(
            settings,
            pricing,
            leasing_client(settings),
            seller_exclusions,
            DromTrimCatalog(
                CodexClient(
                    settings.codex_executable,
                    settings.codex_timeout_seconds,
                    model=settings.codex_text_model,
                    reasoning_effort=settings.codex_text_reasoning_effort,
                    web_search=True,
                ),
                cache=result_cache,
                browser=reference_search
                if settings.reference_search_engine != "disabled"
                else None,
                interpretation_client=leasing_client(settings),
            ),
            result_cache,
            provider_factory=partial(
                get_provider,
                avito=avito,
                apify=apify if settings.avito_mail_search == "apify" else None,
            ),
            read_avito=avito.get_listing_by_url,
            modification_catalog=CodexModificationCatalog(leasing_client(settings, web_search=True)),
            read_listing=DirectListingProcessor(avito=avito).read_listing,
        )


type StoreScope = Callable[[], AbstractAsyncContextManager[MailStore]]


def retry_delay(failures: int) -> int:
    """Рассчитывает задержку повторной попытки в секундах."""
    return min(30 * 2 ** min(failures - 1, 4), MAX_TRANSIENT_RETRY_SECONDS)


async def mark_processed_read(
    store: MailStore,
    mailbox: Mailbox,
    uid: int,
    validity: int,
) -> bool:
    """Выставляет флаг прочтения и удаляет отложенное действие после успеха."""
    try:
        await asyncio.to_thread(mailbox.mark_read, uid, validity)
    except Exception:
        log.warning("Unable to mark processed mail UID %s as read; will retry", uid, exc_info=True)
        return False
    await store.delete_flag(validity, uid)
    return True


async def archive_reply(store: MailStore, mailbox: Mailbox, outgoing: EmailMessage) -> bool:
    """Архивирует уже отправленный ответ с возможностью отдельного повтора."""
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
    store: MailStore,
    mailbox: Mailbox,
    entry: OutgoingMail,
    outgoing_id: str,
    recipients: tuple[str, ...],
) -> bool:
    """Разрешает один повтор только после успешной сверки без найденного ответа."""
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


async def send_queued_replies(store: MailStore, mailbox: Mailbox) -> None:
    """Отправляет готовые ответы, сверяя неизвестный результат с почтой до повтора."""
    for due in await store.due_outgoing():
        entry = await store.claim_outgoing(due["message_id"])
        if entry is None:
            continue
        message_id, uid, validity = entry.message_id, entry.uid, entry.validity
        with log_context(mail_uid=uid):
            try:
                parser = BytesParser(_class=EmailMessage, policy=policy.default)
                outgoing = parser.parsebytes(entry.message)
                if not outgoing["Message-ID"]:
                    raise InvalidInput("Prepared mail has no Message-ID")
                outgoing_id = str(outgoing["Message-ID"])
                addresses = [
                    str(value) for key in ("To", "Cc", "Bcc") for value in outgoing.get_all(key, [])
                ]
                recipients = tuple(address for _, address in getaddresses(addresses) if address)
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


async def _classify_with_retry(message: IncomingMail, classifier: CompletionClient) -> MailKind:
    """Повторяет классификацию после тайм-аута и оставляет решение оператору при втором сбое."""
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


async def _needs_offer(store: MailStore, claim: ClaimedMail, processing: MailProcessing) -> bool:
    """Классифицирует письмо и завершает обращения, не требующие поиска."""
    message = claim.message
    if message.parse_error:
        await store.set_category(claim, "uncertain")
        await store.finish_message(
            claim, "invalid_message", processing_error="Не удалось прочитать письмо."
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


async def _queue_offers(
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


async def _finish_search(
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
                settings, claim.message, result.diagnostics.request_summary() or result.name,
            )
    if any(result.offer for result in results):
        await _queue_offers(store, mailbox, claim, results)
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
        groups=ReviewGroups(groups=[
            ReviewGroup(
                name=result.name,
                urls=result.diagnostics.review_urls(),
                budget_rub=result.diagnostics.budget_rub,
            )
            for result in results
        ]),
        search_summary=search_summary(results),
        comparison=offer_comparison(results),
        notification_reason="\n".join(
            dict.fromkeys(r.reason or "Поиск завершён без подходящих вариантов." for r in results),
        ),
    )


async def _search_vehicle(
    store: MailStore,
    claim: ClaimedMail,
    processing: MailProcessing,
    filters: CarSearchFilters,
    excluded_sellers: SellerRules,
    totals: OfferDiagnostics,
    deadline: float,
    *,
    next_vehicle: bool,
) -> VehicleResult:
    """Изолирует таймер, диагностику и промежуточное КП одной машины от остальных."""
    name = f"{filters.brand} {filters.model}"
    diagnostics = OfferDiagnostics(budget_rub=filters.budget_rub)
    prepared: PreparedOffer | None = None
    budget = asyncio.timeout_at(deadline)
    remaining: float | None = None

    def remember_offer(candidate: PreparedOffer) -> None:
        """Сохраняет готовое КП на случай истечения срока в следующей партии."""
        nonlocal prepared
        prepared = candidate

    async def report_progress(stage: OfferStage, providers: ProviderProgress | None) -> None:
        """Исключает фото и PDF из срока поиска и суммирует выдачу площадок по письму."""
        nonlocal remaining, next_vehicle
        end = budget.when()
        now = asyncio.get_running_loop().time()
        if stage in (OfferStage.PREPARING_PHOTOS, OfferStage.CREATING_PDF):
            if end is not None:
                remaining = max(0.0, end - now)
                budget.reschedule(None)
        elif remaining is not None:
            budget.reschedule(now + remaining)
            remaining = None
        results = None
        if stage == OfferStage.SEARCHING:
            totals.include_results(diagnostics)
            results = totals.search_results()
        await store.set_progress(
            claim, stage, providers, search_results=results or None, next_vehicle=next_vehicle,
        )
        if stage == OfferStage.SEARCHING:
            next_vehicle = False
        log.info("Этап обработки заявки: %s", stage.value)

    try:
        async with budget:
            offer = await prepare_offer(
                filters,
                processing.settings,
                processing.pricing.leasing_vat_rate,
                processing.pricing.markup,
                report_progress=report_progress,
                on_prepared=remember_offer,
                diagnostics=diagnostics,
                excluded_sellers=excluded_sellers,
                trim_catalog=processing.trim_catalog,
                result_cache=processing.result_cache,
                provider_factory=processing.provider_factory,
                read_avito=processing.read_avito,
                modification_catalog=processing.modification_catalog,
            )
    except SQLAlchemyError:
        raise
    except NoPreparedOffer as exc:
        return VehicleResult(name, diagnostics, reason=str(exc))
    except OfferPreparationError as exc:
        log.warning("Не удалось подготовить КП: %s", type(exc).__name__)
        return VehicleResult(name, diagnostics, reason=str(exc), failed=True)
    except TimeoutError:
        if not budget.expired() or prepared is None:
            return VehicleResult(
                name, diagnostics, reason="Превышено время обработки заявки.", failed=True,
            )
        log.warning("Срок поиска истёк, используем лучшее проверенное КП")
        offer = prepared
    except Exception:
        log.exception("Ошибка подбора автомобиля")
        return VehicleResult(
            name, diagnostics, reason="Не удалось обработать заявку и подготовить КП.", failed=True,
        )
    return VehicleResult(name, diagnostics, offer if offer and offer.pdf else None)


async def _prepare_choice(
    store: MailStore,
    claim: ClaimedMail,
    processing: MailProcessing,
    excluded_sellers: SellerRules,
    url: str,
) -> PreparedOffer:
    """Загружает один вариант без разбора письма, новой выдачи и автоматической замены."""
    if not processing.read_listing:
        raise NoPreparedOffer("Загрузка выбранной карточки недоступна.")

    async def report_stage(stage: OfferStage) -> None:
        """Передаёт этап подготовки с сохранением результатов исходного поиска."""
        await store.set_progress(claim, stage)

    await report_stage(OfferStage.LOADING_LISTINGS)
    listing = await processing.read_listing(url)
    return await prepare_selected_offer(
        listing,
        processing.settings,
        processing.pricing.leasing_vat_rate,
        processing.pricing.markup,
        report_stage=report_stage,
        excluded_sellers=excluded_sellers,
        result_cache=processing.result_cache,
    )


async def _prepare_preview(
    store: MailStore,
    claim: ClaimedMail,
    processing: MailProcessing,
    excluded_sellers: SellerRules,
    batch: OfferBatch,
) -> None:
    """Сохраняет расчёт и PDF для всех выбранных машин либо оставляет письмо без ответа."""
    documents = []
    prices = []
    for pick in batch.picks:
        try:
            offer = await _prepare_choice(store, claim, processing, excluded_sellers, pick.url)
        except (OfferPreparationError, QuoteError) as exc:
            raise NoPreparedOffer(f"Автомобиль №{pick.position + 1}. {exc}") from exc
        if not offer.calculation or not offer.vehicle:
            raise NoPreparedOffer("Не удалось подтвердить цену выбранного автомобиля.")
        documents.append(offer.pdf)
        prices.append(DraftPrice(
            vehicle=offer.vehicle, calculation=offer.calculation,
            listing_city=offer.listing_city, seller_type=offer.seller_type,
        ))
    await store.save_preview(claim, batch.model_copy(update={"prices": prices}), documents)


def _confirmed_results(batch: OfferBatch, documents: tuple[bytes, ...]) -> list[VehicleResult]:
    """Восстанавливает подтверждённые предложения без новых запросов и пересчёта цены."""
    results = []
    for pick, price, pdf in zip(batch.picks, batch.prices, documents, strict=True):
        offer = PreparedOffer(
            pdf=pdf, listing_url=pick.url, vehicle=price.vehicle,
            price_rub=price.calculation.total_rub,
            listing_price_rub=price.calculation.listing_price_rub,
            listing_city=price.listing_city, seller_type=price.seller_type,
            calculation=price.calculation,
        )
        results.append(VehicleResult(price.vehicle, OfferDiagnostics(), offer))
    return results


async def process_message(
    store: MailStore,
    mailbox: Mailbox,
    claim: ClaimedMail,
    processing: MailProcessing,
) -> None:
    """Классифицирует письмо один раз и выполняет подбор по каждой позиции по порядку."""
    message = claim.message
    settings = processing.settings
    failure_reason = "Не удалось определить тип обращения."
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settings.leasing_search_timeout_seconds
    with log_context(mail_uid=message.uid):
        try:
            async with asyncio.timeout_at(deadline):
                if not await _needs_offer(store, claim, processing):
                    return
                failure_reason = "Не удалось обработать заявку и подготовить КП."
                if claim.batch and claim.documents:
                    confirmed = _confirmed_results(claim.batch, claim.documents)
                    await _queue_offers(store, mailbox, claim, confirmed)
                    return
                excluded_sellers = (
                    SellerRules.from_entries(await processing.seller_exclusions.list())
                    if processing.seller_exclusions is not None
                    else SellerRules()
                )
                if claim.batch:
                    await _prepare_preview(store, claim, processing, excluded_sellers, claim.batch)
                    return
                if claim.selected_listing_url:
                    offer = await _prepare_choice(
                        store, claim, processing, excluded_sellers, claim.selected_listing_url,
                    )
                    choice = VehicleResult(offer.vehicle or "Автомобиль", OfferDiagnostics(), offer)
                    failure_reason = "Не удалось подготовить ответ к отправке."
                    await _queue_offers(store, mailbox, claim, [choice])
                    return
                await store.set_progress(claim, OfferStage.EXTRACTING_REQUEST)
                requests = await mail_requests(
                    EmailSearchRequest(
                        subject=message.subject,
                        body=message.text,
                        is_reply=bool(message.references.strip()),
                    ),
                    settings,
                    processing.result_cache,
                )
                await store.save_parameters(
                    claim,
                    [extracted_parameters(item) if item else None for item in requests],
                )
            totals = OfferDiagnostics()
            results: list[VehicleResult] = []
            for index, filters in enumerate(requests, 1):
                if filters is None:
                    results.append(
                        VehicleResult(
                            f"Позиция №{index}",
                            OfferDiagnostics(),
                            reason="Не удалось извлечь параметры автомобиля из письма.",
                            failed=True,
                        ),
                    )
                    continue
                if index > 1:
                    deadline = loop.time() + settings.leasing_search_timeout_seconds
                with log_context(vehicle_index=index):
                    started = monotonic()
                    result = await _search_vehicle(
                        store, claim, processing, filters, excluded_sellers, totals, deadline,
                        next_vehicle=index > 1,
                    )
                    results.append(result)
                    log.info(
                        "Поиск завершён: КП=%s duration_seconds=%.1f",
                        bool(result.offer), monotonic() - started,
                    )
            failure_reason = "Не удалось подготовить ответ к отправке."
            await _finish_search(store, mailbox, claim, settings, results)
            return
        except SQLAlchemyError:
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
            NO_OFFER_STATUS if claim.selected_listing_url or claim.batch
            else "failed_or_delivery_unknown",
            processing_error=failure_reason,
            notification_reason=failure_reason,
        )


async def monitor_cancellation(
    task: asyncio.Task[None],
    claim: ClaimedMail,
    open_store: StoreScope,
) -> None:
    """Ждёт завершения обработки и проверяет отмену через отдельную сессию БД."""
    while not task.done():
        done, _ = await asyncio.wait({task}, timeout=CANCELLATION_CHECK_SECONDS)
        if done:
            return
        async with open_store() as monitor:
            if await monitor.is_cancelled(claim.message.message_id):
                task.cancel()
                log.info("Cancelled mail processing for UID %s", claim.message.uid)
                return


async def process_next(
    open_store: StoreScope,
    validity: int,
    mailbox: Mailbox,
    processing: MailProcessing,
) -> bool:
    """Захватывает одно письмо в собственной сессии."""
    async with open_store() as message_store:
        claim = await message_store.claim_message(validity)
        if claim is None:
            return False
        async with asyncio.TaskGroup() as work:
            task = work.create_task(process_message(message_store, mailbox, claim, processing))
            await monitor_cancellation(task, claim, open_store)
        return True


async def process_pending(
    store: MailStore,
    mailbox: Mailbox,
    validity: int,
    processing: MailProcessing,
    open_store: StoreScope,
    concurrency: int,
    *,
    inbox_error: ImapReadError | OSError | imaplib.IMAP4.error | None = None,
    followups: FollowupSender | None = None,
) -> None:
    """Готовит ответы из БД, откладывая доставку до успешной сверки поколения ящика.

    После завершения заданий передаёт неустранённый сбой IMAP в цикл повторов.
    """

    take = partial(process_next, open_store, validity, mailbox, processing)
    ready = asyncio.Event()
    finished = False
    maintenance = asyncio.Event()
    feedback_ready = asyncio.Event()

    async def send_ready() -> None:
        """Последовательно отправляет ответы через выделенную сессию, пока идёт поиск."""
        while True:
            await ready.wait()
            ready.clear()
            final_pass = finished
            if inbox_error is not None:
                if final_pass:
                    return
                continue
            if feedback_ready.is_set():
                feedback_ready.clear()
                await send_feedback(store.session, mailbox, store.mailbox, followups)
            await send_queued_replies(store, mailbox)
            if maintenance.is_set():
                maintenance.clear()
                await _archive_pending(store, mailbox)
                await _mark_pending(store, mailbox, validity)
            if final_pass:
                return

    interval = processing.settings.mail_poll_interval_seconds
    deadline = monotonic() + interval
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(send_ready())
        active = {tasks.create_task(take()) for _ in range(concurrency)}
        while active:
            done, active = await asyncio.wait(
                active,
                timeout=max(0.0, deadline - monotonic()),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                if task.result():
                    ready.set()
                    active.add(tasks.create_task(take()))
            if active and monotonic() >= deadline:
                async with open_store() as inbox:
                    try:
                        inbox_drained = await _receive_pending(inbox, mailbox, validity)
                    except (ImapReadError, OSError, imaplib.IMAP4.error) as error:
                        inbox_error = error
                        log.warning("Сбой IMAP во время подбора, повторим при следующем опросе")
                    else:
                        inbox_error = None
                        if inbox_drained:
                            feedback_ready.set()
                        maintenance.set()
                        ready.set()
                        for _ in range(concurrency - len(active)):
                            active.add(tasks.create_task(take()))
                deadline = monotonic() + interval
        finished = True
        ready.set()
    if inbox_error is not None:
        raise inbox_error


async def _receive_pending(
    store: MailStore,
    mailbox: Mailbox,
    expected_validity: int,
    cursor: int | None = None,
) -> bool:
    """Принимает письма во время длительного поиска, проверяя поколение ящика до записи."""
    if cursor is None:
        validity, cursor = await store.cursor()
        if validity != expected_validity or cursor is None:
            raise StateConflict("Курсор почтового ящика изменился")
    current, messages = await asyncio.to_thread(mailbox.read_after, cursor)
    if current != expected_validity:
        raise StateConflict("IMAP UIDVALIDITY changed; operator must reconcile mailbox state")
    await store.ingest(current, messages)
    log.info("Mail check: cursor UID %s, new messages %s", cursor, len(messages))
    return len(messages) < 50


async def poll(
    store: MailStore,
    mailbox: Mailbox,
    processing: MailProcessing,
    open_store: StoreScope,
    concurrency: int,
    followups: FollowupSender | None = None,
) -> None:
    """Сверяет поколение ящика, принимает новые письма и завершает ожидающие действия."""
    expected_validity, cursor = await store.cursor()
    if expected_validity is None:
        validity, uid = await asyncio.to_thread(mailbox.latest_uid)
        await store.initialize_cursor(validity, uid)
        log.info("Initialized mail cursor; existing messages are skipped")
        return
    if cursor is None:
        raise StateConflict("Курсор почтового ящика повреждён")
    validity = expected_validity
    inbox_error = None
    try:
        inbox_drained = await _receive_pending(store, mailbox, validity, cursor)
    except (ImapReadError, OSError, imaplib.IMAP4.abort) as error:
        inbox_error = error
        log.warning("IMAP недоступен, обрабатываем сохранённые заявки без отправки ответов")
    else:
        if inbox_drained:
            await send_feedback(store.session, mailbox, store.mailbox, followups)
        await send_queued_replies(store, mailbox)
        await _archive_pending(store, mailbox)
    await process_pending(
        store,
        mailbox,
        validity,
        processing,
        open_store,
        concurrency,
        inbox_error=inbox_error,
        followups=followups,
    )
    await _mark_pending(store, mailbox, validity)


async def _archive_pending(store: MailStore, mailbox: Mailbox) -> None:
    """Повторяет только запись уже отправленных ответов в папку отправленных."""
    for copy in await store.pending_copies():
        outgoing = BytesParser(_class=EmailMessage, policy=policy.default).parsebytes(
            bytes(copy["message"])
        )
        if not await archive_reply(store, mailbox, outgoing):
            break


async def _mark_pending(store: MailStore, mailbox: Mailbox, validity: int) -> None:
    """Повторяет установку флагов прочтения текущего поколения ящика."""
    for flag in await store.pending_flags(validity):
        if not await mark_processed_read(store, mailbox, flag["uid"], validity):
            break


async def poll_with_retry_delay(
    store: MailStore,
    mailbox: Mailbox,
    processing: MailProcessing,
    failures: int,
    interval: int,
    open_store: StoreScope,
    concurrency: int,
    followups: FollowupSender | None = None,
) -> tuple[int, int]:
    """Выполняет цикл опроса и возвращает счётчик сбоев и задержку."""
    try:
        await poll(store, mailbox, processing, open_store, concurrency, followups)
    except (SQLAlchemyError, ExceptionGroup):
        raise
    except (ImapReadError, OSError, imaplib.IMAP4.abort):
        failures += 1
        delay = retry_delay(failures)
        log.warning("Temporary mail connection failure; retry in %s seconds", delay, exc_info=True)
        return failures, delay
    except Exception:
        log.exception("Mail poll failed; retry in %s seconds", interval)
        return 0, interval
    return 0, interval


async def restore_history(store: MailStore, mailbox: Mailbox, validity: int) -> None:
    """Восстанавливает прежние пропуски без повторного запуска классификации и поиска."""
    before: int | None = None
    while uids := await store.missing_uids(validity, before):
        messages = await asyncio.to_thread(mailbox.read_existing, validity, uids)
        await store.restore_ignored(validity, messages)
        before = uids[-1]


async def _restore_on_start(open_store: StoreScope, mailbox: Mailbox, validity: int) -> None:
    """Изолирует восстановление истории от приёма новых заявок и отправки ответов."""
    try:
        async with open_store() as store:
            await restore_history(store, mailbox, validity)
    except (ImapReadError, OSError, imaplib.IMAP4.error) as error:
        log.warning("Восстановление истории прервано до перезапуска: %s", type(error).__name__)
    except Exception:
        log.exception("Не удалось восстановить историю писем, приём новых заявок продолжится")


async def main() -> None:
    """Держит блокировку ящика и запускает опрос с отдельной сессией на каждое задание."""
    container = make_async_container(ApplicationProvider(), MailWorkerProvider())
    try:
        processing = await container.get(MailProcessing)
        settings = processing.settings
        mailbox = await container.get(Mailbox)

        @asynccontextmanager
        async def open_store() -> AsyncIterator[MailStore]:
            """Выдаёт отдельную сессию БД для одного полученного письма."""
            async with container() as scope:
                yield await scope.get(MailStore)

        async with container() as lock_scope, container() as work_scope:
            lock_session = await lock_scope.get(AsyncSession)
            store = await work_scope.get(MailStore)
            followups = await work_scope.get(FollowupSender)
            key = "ast-mail-worker:" + store.mailbox
            if not await lock_session.scalar(
                select(func.pg_try_advisory_lock(func.hashtextextended(key, 0)))
            ):
                raise StateConflict("Для этого почтового ящика уже запущен воркер PostgreSQL")
            reports = await container.get(TelegramReports)
            background = [
                asyncio.create_task(reports.run()),
                asyncio.create_task(reports.poll_claims()),
            ]
            try:
                await store.ensure_cursor()
                await store.recover_sending()
                await recover_feedback(store.session, store.mailbox)
                validity, _ = await store.cursor()
                if validity is not None:
                    await store.recover_processing(validity)
                    background.append(
                        asyncio.create_task(_restore_on_start(open_store, mailbox, validity)),
                    )
                failures = 0
                while True:
                    # Detect a lost session before doing any mailbox work: the
                    # advisory lock is tied to this database connection.
                    await lock_session.execute(select(1))
                    failures, delay = await poll_with_retry_delay(
                        store,
                        mailbox,
                        processing,
                        failures,
                        settings.mail_poll_interval_seconds,
                        open_store,
                        settings.mail_processing_concurrency,
                        followups,
                    )
                    await asyncio.sleep(delay)
            finally:
                for task in background:
                    task.cancel()
                await asyncio.gather(*background, return_exceptions=True)
                if lock_session.is_active:
                    await lock_session.execute(
                        select(func.pg_advisory_unlock(func.hashtextextended(key, 0)))
                    )
    finally:
        await container.close()


if __name__ == "__main__":
    configure_logging("leasing")
    asyncio.run(main())
