"""Почтовый воркер с PostgreSQL: очередь SMTP и история заявок."""

import asyncio
import imaplib
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from functools import partial
from pathlib import Path
from time import monotonic

import httpx
from dishka import Provider, Scope, make_async_container, provide
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import OfferPricing, Settings
from app.core.logging import configure_logging
from app.domain.errors import StateConflict
from app.domain.seller_exclusions import SellerExclusions
from app.infra.container import ApplicationProvider
from app.infra.file_cache import managed_cache
from app.infra.followup_mailbox import ImapFollowupMailbox
from app.infra.listings import ListingLoader
from app.infra.mail.manual_search import notify_manual_search
from app.infra.mail_followups import PostgresFollowups
from app.infra.telegram import TelegramBot
from app.llm.codex_cli import CodexClient
from app.llm.modification_catalog import CodexModificationCatalog
from app.llm.vehicle_request import offer_client
from app.mail.feedback import recover_feedback, send_feedback
from app.mail.followups import FollowupSender
from app.mail.scenarios.delivery import (
    archive_reply,
    mark_processed_read,
    retry_delay,
    send_queued_replies,
)
from app.mail.scenarios.dependencies import MailProcessing
from app.mail.scenarios.process_message import process_message
from app.mail.store import ClaimedMail, MailStore
from app.mail.telegram import CabinetRelay, TelegramReports
from app.offers.ports import OfferAdapters, OfferClients
from app.providers.avito import AvitoProvider
from app.providers.avtonika import avtonika_client
from app.providers.browser_reference import BrowserReferenceSearch
from app.providers.registry import get_provider
from app.providers.trim_catalog import DromTrimCatalog
from app.quotes.ports import Cache
from app.quotes.scenarios.prepare_from_url import ReadSelectedListing
from app.services.mailbox import (
    ImapReadError,
    Mailbox,
)
from app.services.offer_workflow import (
    offer_adapters,
)
from app.services.photo.offer import OfferPhotoClient
from app.services.reference_search import ReferenceSearch

log = logging.getLogger("app.mail.worker")
CANCELLATION_CHECK_SECONDS = 2


class MailWorkerProvider(Provider):
    """Собирает зависимости IMAP, SMTP и обработки писем при запуске воркера."""

    @provide(scope=Scope.REQUEST)
    def followups(self, store: MailStore, mailbox: Mailbox) -> FollowupSender:
        """Использует ту же сессию и тот же ящик, что и при сверке входящих.

        :param store: Хранилище состояния почтового ящика.
        :param mailbox: Почтовый ящик для операции.
        :returns: Отправитель повторных писем.
        """
        return FollowupSender(PostgresFollowups(store), ImapFollowupMailbox(mailbox))

    @provide(scope=Scope.APP)
    async def reports(
        self,
        settings: Settings,
        sessions: async_sessionmaker[AsyncSession],
    ) -> AsyncIterator[TelegramReports]:
        """Выделяет очереди Telegram свой HTTP-клиент и независимые сессии БД.

        :param settings: Настройки приложения.
        :param sessions: Фабрика сессий базы данных.
        :yields: Клиент отчётов на время работы.
        """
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
                cabinet=CabinetRelay(
                    str(settings.telegram_cabinet_api).rstrip("/"),
                    settings.channel_telegram_secret,
                    settings.telegram_cabinet_user_id,
                )
                if settings.shared_telegram
                else None,
            )

    @provide(scope=Scope.APP)
    async def avito(self, settings: Settings) -> AsyncIterator[AvitoProvider]:
        """Держит отдельный профиль почтового поиска до остановки воркера.

        :param settings: Настройки приложения.
        :yields: Клиент Авито на время работы.
        """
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
        """Создаёт клиент почтового ящика с общими учётными данными.

        :param settings: Настройки приложения.
        :returns: Клиент почтового ящика.
        """
        return Mailbox.from_settings(settings)

    @provide(scope=Scope.APP)
    async def result_cache(self, settings: Settings) -> AsyncIterator[Cache]:
        """Хранит успешные результаты в постоянном томе документов.

        :param settings: Настройки приложения.
        :yields: Кэш результатов на время обработки.
        """
        async with managed_cache(Path(settings.storage_path) / ".result-cache") as cache:
            yield cache

    @provide(scope=Scope.APP)
    def reference_search(self, settings: Settings) -> ReferenceSearch:
        """Собирает браузерный источник публичных сведений о комплектациях.

        :param settings: Настройки приложения.
        :returns: Сервис справочного поиска.
        """
        engine = settings.reference_search_engine
        return BrowserReferenceSearch(
            engine="bing" if engine == "disabled" else engine,
            executable_path=settings.browser_executable_path or "/usr/bin/chromium",
        )

    @provide(scope=Scope.APP)
    def clients(self, settings: Settings) -> OfferClients:
        """Создаёт клиенты для разбора, справочника, анализа карточек и ретуши.

        :param settings: Настройки приложения.
        :returns: Клиенты подготовки предложений.
        """
        timeout = max(settings.codex_timeout_seconds, 90)
        return OfferClients(
            extraction=offer_client(settings),
            engine=offer_client(settings, web_search=True),
            analysis=offer_client(settings.model_copy(update={"codex_timeout_seconds": timeout})),
            photos=OfferPhotoClient(settings),
        )

    @provide(scope=Scope.APP)
    def adapters(self, clients: OfferClients) -> OfferAdapters:
        """Предоставляет операции подбора для почтового процесса.

        :param clients: Клиенты разбора заявки, анализа объявлений и проверки фотографий.
        :returns: Адаптеры для подготовки предложений.
        """
        return offer_adapters(clients)

    @provide(scope=Scope.APP)
    async def avtonika_http(self, settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
        """Переиспользует соединения Автоники до остановки воркера.

        :param settings: Настройки подключения к Автонике.
        :yields: Клиент для поиска и проверки доступности объявлений.
        """
        async with avtonika_client(settings.avtonika_api_url) as client:
            yield client

    @provide(scope=Scope.APP)
    def processing(
        self,
        settings: Settings,
        pricing: OfferPricing,
        seller_exclusions: SellerExclusions,
        result_cache: Cache,
        reference_search: ReferenceSearch,
        avito: AvitoProvider,
        avtonika_http: httpx.AsyncClient,
        adapters: OfferAdapters,
        clients: OfferClients,
    ) -> MailProcessing:
        """Загружает тарифы из окружения и готовит клиент классификации.

        :param settings: Настройки приложения.
        :param pricing: Параметры наценки и НДС.
        :param seller_exclusions: Хранилище исключений продавцов.
        :param result_cache: Кэш результатов анализа.
        :param reference_search: Поиск справочных данных.
        :param avito: Клиент площадки Авито.
        :param avtonika_http: Пул соединений с API Автоники.
        :param adapters: Операции загрузки, анализа и подготовки КП.
        :param clients: Клиенты разбора заявки, анализа объявлений и проверки фотографий.
        :returns: Зависимости обработки входящих писем.
        """
        return MailProcessing(
            settings,
            pricing,
            clients.extraction,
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
                interpretation_client=clients.extraction,
            ),
            result_cache,
            provider_factory=partial(get_provider, avito=avito, avtonika_http=avtonika_http),
            read_avito=avito.get_listing_by_url,
            modification_catalog=CodexModificationCatalog(clients.engine),
            read_listing=ReadSelectedListing(
                ListingLoader(avito.get_listing_by_url),
            ).read_listing,
            adapters=adapters,
            notify_manual_search=partial(notify_manual_search, settings),
            storage_errors=(SQLAlchemyError,),
        )


type StoreScope = Callable[[], AbstractAsyncContextManager[MailStore]]


async def monitor_cancellation(
    task: asyncio.Task[None],
    claim: ClaimedMail,
    open_store: StoreScope,
) -> None:
    """Ждёт завершения обработки и проверяет отмену через отдельную сессию БД.

    :param task: Асинхронная задача под наблюдением.
    :param claim: Захваченное письмо с токеном обработки.
    :param open_store: Открытие хранилища в отдельной сессии.
    """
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
    """Захватывает одно письмо в собственной сессии.

    :param open_store: Открытие хранилища в отдельной сессии.
    :param validity: Поколение ящика IMAP (UIDVALIDITY).
    :param mailbox: Почтовый ящик для операции.
    :param processing: Зависимости обработки почтовой заявки.
    :returns: True, если удалось захватить письмо.
    """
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

    :param store: Хранилище состояния почтового ящика.
    :param mailbox: Почтовый ящик для операции.
    :param validity: Поколение ящика IMAP (UIDVALIDITY).
    :param processing: Зависимости обработки почтовой заявки.
    :param open_store: Открытие хранилища в отдельной сессии.
    :param concurrency: Число одновременных операций.
    :param inbox_error: Ошибка чтения входящих писем.
    :param followups: Отправитель повторных писем или None для отключения отправки.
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
    """Принимает письма во время длительного поиска, проверяя поколение ящика до записи.

    :param store: Хранилище состояния почтового ящика.
    :param mailbox: Почтовый ящик для операции.
    :param expected_validity: Ожидаемое поколение почтового ящика.
    :param cursor: Позиция продолжения выборки.
    :returns: True, если входящие прочитаны до конца.
    :raises StateConflict: Поколение или курсор ящика изменились во время чтения.
    """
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
    """Сверяет поколение ящика, принимает новые письма и завершает ожидающие действия.

    :param store: Хранилище состояния почтового ящика.
    :param mailbox: Почтовый ящик для операции.
    :param processing: Зависимости обработки почтовой заявки.
    :param open_store: Открытие хранилища в отдельной сессии.
    :param concurrency: Число одновременных операций.
    :param followups: Отправитель повторных писем или None для отключения отправки.
    :raises StateConflict: Курсор почтового ящика повреждён.
    """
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
    """Повторяет только запись уже отправленных ответов в папку отправленных.

    :param store: Хранилище состояния почтового ящика.
    :param mailbox: Почтовый ящик для операции.
    """
    for copy in await store.pending_copies():
        outgoing = BytesParser(_class=EmailMessage, policy=policy.default).parsebytes(
            bytes(copy["message"])
        )
        if not await archive_reply(store, mailbox, outgoing):
            break


async def _mark_pending(store: MailStore, mailbox: Mailbox, validity: int) -> None:
    """Повторяет установку флагов прочтения текущего поколения ящика.

    :param store: Хранилище состояния почтового ящика.
    :param mailbox: Почтовый ящик для операции.
    :param validity: Поколение ящика IMAP (UIDVALIDITY).
    """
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
    """Выполняет цикл опроса и возвращает счётчик сбоев и задержку.

    :param store: Хранилище состояния почтового ящика.
    :param mailbox: Почтовый ящик для операции.
    :param processing: Зависимости обработки почтовой заявки.
    :param failures: Число неудачных попыток.
    :param interval: Период опроса ящика в секундах.
    :param open_store: Открытие хранилища в отдельной сессии.
    :param concurrency: Число одновременных операций.
    :param followups: Отправитель повторных писем или None для отключения отправки.
    :returns: Число последовательных сбоев и задержка до опроса в секундах.
    """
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
    """Восстанавливает прежние пропуски без повторного запуска классификации и поиска.

    :param store: Хранилище состояния почтового ящика.
    :param mailbox: Почтовый ящик для операции.
    :param validity: Поколение ящика IMAP (UIDVALIDITY).
    """
    before: int | None = None
    while uids := await store.missing_uids(validity, before):
        messages = await asyncio.to_thread(mailbox.read_existing, validity, uids)
        await store.restore_ignored(validity, messages)
        before = uids[-1]


async def _restore_on_start(open_store: StoreScope, mailbox: Mailbox, validity: int) -> None:
    """Изолирует восстановление истории от приёма новых заявок и отправки ответов.

    :param open_store: Открытие хранилища в отдельной сессии.
    :param mailbox: Почтовый ящик для операции.
    :param validity: Поколение ящика IMAP (UIDVALIDITY).
    """
    try:
        async with open_store() as store:
            await restore_history(store, mailbox, validity)
    except (ImapReadError, OSError, imaplib.IMAP4.error) as error:
        log.warning("Восстановление истории прервано до перезапуска: %s", type(error).__name__)
    except Exception:
        log.exception("Не удалось восстановить историю писем, приём новых заявок продолжится")


async def main() -> None:
    """Держит блокировку ящика и запускает опрос с отдельной сессией на каждое задание.

    :raises StateConflict: Для этого почтового ящика уже запущен воркер PostgreSQL.
    """
    container = make_async_container(ApplicationProvider(), MailWorkerProvider())
    try:
        processing = await container.get(MailProcessing)
        settings = processing.settings
        mailbox = await container.get(Mailbox)

        @asynccontextmanager
        async def open_store() -> AsyncIterator[MailStore]:
            """Выдаёт отдельную сессию БД для одного полученного письма.

            :yields: Хранилище на время работы с сессией.
            """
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
    configure_logging("mail-worker")
    asyncio.run(main())
