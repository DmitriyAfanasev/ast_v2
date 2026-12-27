"""Почтовый воркер с PostgreSQL: очередь SMTP и история заявок."""

import asyncio
import imaplib
import logging
from collections.abc import AsyncIterator, Callable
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
from app.domain.errors import InvalidInput, StateConflict
from app.domain.seller_exclusions import SellerExclusions, seller_key
from app.infra.container import ApplicationProvider
from app.infra.file_cache import managed_cache
from app.infra.telegram import TelegramBot, TelegramUnavailable, telegram_target
from app.llm.codex_cli import CodexClient, CompletionClient
from app.llm.leasing import EmailSearchRequest, MailKind, classify_mail, leasing_client
from app.mail.feedback import recover_feedback, send_feedback
from app.mail.models import NO_OFFER_STATUS, RESEND_UNCONFIRMED
from app.mail.notifications import is_service_message
from app.mail.store import ClaimedMail, MailStore, OutgoingMail
from app.mail.telegram import TelegramReports
from app.providers.avito import AvitoProvider
from app.providers.browser_reference import BrowserReferenceSearch
from app.providers.registry import get_provider
from app.providers.trim_catalog import DromTrimCatalog
from app.quotes.ports import Cache
from app.services.leasing_workflow import NoPreparedOffer, PreparedOffer, prepare_offer
from app.services.mailbox import (
    ImapReadError,
    IncomingMail,
    Mailbox,
    PartialDeliveryError,
    RetryableSendError,
)
from app.services.marketplace_search import OfferPreparationError, ProviderFactory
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
    diagnostics: OfferDiagnostics,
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
        f"{escape(diagnostics.request_summary())}\n\n"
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


class MailWorkerProvider(Provider):
    """Собирает зависимости IMAP, SMTP и обработки писем при запуске воркера."""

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
            )

    @provide(scope=Scope.APP)
    async def avito(self, settings: Settings) -> AsyncIterator[AvitoProvider]:
        """Держит отдельный профиль почтового поиска до остановки воркера."""
        path = settings.avito_browser_profile_path
        mail_settings = settings.model_copy(
            update={"avito_browser_profile_path": path.with_name(path.name + "-mail")},
        )
        browser = AvitoProvider(mail_settings)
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
            provider_factory=partial(get_provider, avito=avito),
            read_avito=avito.get_listing_by_url,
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
    try:
        return await classify_mail(message.subject, message.text, classifier)
    except TimeoutError:
        log.warning("Истёк срок классификации письма, повторяем один раз")
    try:
        return await classify_mail(message.subject, message.text, classifier)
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


async def _queue_offer(
    store: MailStore,
    mailbox: Mailbox,
    claim: ClaimedMail,
    offer: PreparedOffer,
    search_summary: str,
) -> None:
    """Сохраняет готовый ответ вместе с PDF до попытки доставки."""
    message = claim.message
    body = "Направляем предварительное предложение во вложении."
    await store.set_progress(claim, OfferStage.PREPARING_REPLY)
    outgoing = mailbox.build_reply(message, body, offer.pdf)
    part = outgoing.get_body(preferencelist=("plain",))
    response_text = part.get_content() if part else body
    await store.queue_reply(
        claim,
        outgoing.as_bytes(policy=policy.SMTP),
        response_text,
        offer.pdf,
        listing_url=offer.listing_url,
        vehicle=offer.vehicle,
        price_rub=offer.price_rub,
        listing_price_rub=offer.listing_price_rub,
        listing_city=offer.listing_city,
        seller_type=offer.seller_type,
        calculation=offer.calculation,
        search_summary=search_summary,
    )


async def _finish_without_offer(
    store: MailStore,
    settings: Settings,
    claim: ClaimedMail,
    diagnostics: OfferDiagnostics,
    started: float,
    reason: str | None = None,
) -> None:
    """Фиксирует отсутствие КП с краткой причиной для сотрудников и деталями для истории."""
    await _notify_manual_search(settings, claim.message, diagnostics)
    await store.finish_message(
        claim,
        NO_OFFER_STATUS,
        processing_error=diagnostics.summary(reason),
        search_summary=diagnostics.request_summary(),
        notification_reason=reason or "Поиск завершён без подходящих вариантов.",
    )
    log.info("Поиск завершён: КП не подготовлено; duration_seconds=%.1f", monotonic() - started)


async def process_message(
    store: MailStore,
    mailbox: Mailbox,
    claim: ClaimedMail,
    processing: MailProcessing,
) -> None:
    """Сохраняет итог поиска и ставит ответ в очередь только при наличии КП."""
    message = claim.message
    failure_reason = "Не удалось определить тип обращения."
    diagnostics = OfferDiagnostics()
    search_started = monotonic()

    prepared: PreparedOffer | None = None
    budget = asyncio.timeout(processing.settings.leasing_search_timeout_seconds)
    remaining: float | None = None

    def remember_offer(candidate: PreparedOffer) -> None:
        """Сохраняет готовое КП на случай истечения общего срока в следующей партии."""
        nonlocal prepared
        prepared = candidate

    async def report_progress(stage: OfferStage, providers: ProviderProgress | None) -> None:
        """Сохраняет этап только для действующего захвата письма."""
        nonlocal remaining
        deadline = budget.when()
        now = asyncio.get_running_loop().time()
        if stage in (OfferStage.PREPARING_PHOTOS, OfferStage.CREATING_PDF):
            if deadline is not None:
                remaining = max(0.0, deadline - now)
                budget.reschedule(None)
        elif remaining is not None:
            budget.reschedule(now + remaining)
            remaining = None
        results = diagnostics.search_results() if stage == OfferStage.SEARCHING else None
        await store.set_progress(claim, stage, providers, search_results=results or None)
        log.info("Этап обработки заявки: %s", stage.value)

    with log_context(mail_uid=message.uid):
        try:
            try:
                async with budget:
                    if not await _needs_offer(store, claim, processing):
                        return
                    failure_reason = "Не удалось обработать заявку и подготовить КП."
                    excluded_sellers = (
                        frozenset(
                            seller_key(entry.name)
                            for entry in await processing.seller_exclusions.list()
                        )
                        if processing.seller_exclusions is not None
                        else frozenset()
                    )
                    search_started = monotonic()
                    log.info(
                        "Поиск начат; таймаут вызова Codex=%s с",
                        processing.settings.codex_timeout_seconds,
                    )
                    offer = await prepare_offer(
                        EmailSearchRequest(subject=message.subject, body=message.text),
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
                    )
            except TimeoutError as error:
                if not budget.expired():
                    raise
                if prepared is None:
                    raise OfferPreparationError("Превышено время обработки заявки.") from error
                log.warning("Срок поиска истёк, используем лучшее проверенное КП")
                offer = prepared
            if offer is None or not offer.pdf:
                await _finish_without_offer(
                    store,
                    processing.settings,
                    claim,
                    diagnostics,
                    search_started,
                )
                return
            log.info(
                "Поиск завершён: КП подготовлено; duration_seconds=%.1f",
                monotonic() - search_started,
            )
            failure_reason = "Не удалось подготовить ответ к отправке."
            await _queue_offer(store, mailbox, claim, offer, diagnostics.request_summary())
        except SQLAlchemyError:
            # Restart under the mailbox lock so uncertain database commits are recovered.
            raise
        except NoPreparedOffer as exc:
            await _finish_without_offer(
                store,
                processing.settings,
                claim,
                diagnostics,
                search_started,
                str(exc),
            )
        except Exception as exc:
            log.exception("Mail processing failed")
            await store.finish_message(
                claim,
                "failed_or_delivery_unknown",
                processing_error=diagnostics.summary(str(exc))
                if isinstance(exc, OfferPreparationError)
                else failure_reason,
                search_summary=diagnostics.request_summary(),
                notification_reason=str(exc)
                if isinstance(exc, OfferPreparationError)
                else failure_reason,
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
                await send_feedback(store.session, mailbox, store.mailbox)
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
            await send_feedback(store.session, mailbox, store.mailbox)
        await send_queued_replies(store, mailbox)
        await _archive_pending(store, mailbox)
    await process_pending(
        store, mailbox, validity, processing, open_store, concurrency, inbox_error=inbox_error,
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
) -> tuple[int, int]:
    """Выполняет цикл опроса и возвращает счётчик сбоев и задержку."""
    try:
        await poll(store, mailbox, processing, open_store, concurrency)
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
