"""Раздельный запуск приёма писем, подготовки КП, отправки и групповых уведомлений."""

import argparse
import asyncio
import imaplib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from dishka import AsyncContainer, make_async_container
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import configure_logging
from app.domain.errors import StateConflict
from app.infra.container import ApplicationProvider
from app.mail.feedback import recover_feedback, send_feedback
from app.mail.followups import FollowupSender
from app.mail.store import MailStore
from app.mail.telegram import TelegramReports
from app.mail.worker import (
    MailProcessing,
    MailWorkerProvider,
    StoreScope,
    _archive_pending,
    _mark_pending,
    _receive_pending,
    _restore_on_start,
    process_next,
    retry_delay,
    send_queued_replies,
)
from app.services.mailbox import ImapReadError, Mailbox

log = logging.getLogger("app.mail.process")


async def search_pool(
    open_store: StoreScope,
    validity: int,
    mailbox: Mailbox,
    processing: MailProcessing,
) -> None:
    """Пополняет свободные места независимо от длительности остальных подборов.

    :param open_store: Открытие хранилища в отдельной сессии.
    :param validity: Поколение ящика IMAP (UIDVALIDITY).
    :param mailbox: Почтовый ящик для операции.
    :param processing: Зависимости обработки почтовой заявки.
    """

    async def consume() -> None:
        """Берёт следующее задание в отдельной сессии, пока доступна очередь."""
        while True:
            if not await process_next(open_store, validity, mailbox, processing):
                await asyncio.sleep(2)

    async with asyncio.TaskGroup() as group:
        for _ in range(processing.settings.mail_processing_concurrency):
            group.create_task(consume())


async def receive_once(
    store: MailStore,
    mailbox: Mailbox,
    followups: FollowupSender | None = None,
) -> bool:
    """Запускает звонки и сопровождение КП только после полной сверки входящих.

    :param store: Хранилище состояния почтового ящика.
    :param mailbox: Почтовый ящик для операции.
    :param followups: Отправитель повторных писем или None для отключения отправки.
    :returns: True, если сверка входящих завершена.
    """
    validity, cursor = await store.cursor()
    if validity is None:
        generation, uid = await asyncio.to_thread(mailbox.latest_uid)
        await store.initialize_cursor(generation, uid)
        return False
    if not await _receive_pending(store, mailbox, validity, cursor):
        return False
    await send_feedback(store.session, mailbox, store.mailbox, followups)
    return True


async def deliver_once(store: MailStore, mailbox: Mailbox) -> None:
    """Сверяет поколение ящика перед доставкой и не трогает очередь при сбое IMAP.

    :param store: Хранилище состояния почтового ящика.
    :param mailbox: Почтовый ящик для операции.
    :raises StateConflict: Сменилось поколение почтового ящика, отправка остановлена.
    """
    validity, _ = await store.cursor()
    if validity is None:
        return
    if not (
        await store.due_outgoing()
        or await store.pending_copies()
        or await store.pending_flags(validity)
    ):
        return
    if await asyncio.to_thread(mailbox.current_validity) != validity:
        raise StateConflict("Сменилось поколение почтового ящика, отправка остановлена")
    await send_queued_replies(store, mailbox)
    await _archive_pending(store, mailbox)
    await _mark_pending(store, mailbox, validity)


async def transport_loop(
    role: str,
    store: MailStore,
    mailbox: Mailbox,
    interval: int,
    followups: FollowupSender | None,
) -> None:
    """Повторяет временные сбои транспорта, сохраняя задания между попытками.

    :param role: Роль пользователя.
    :param store: Хранилище состояния почтового ящика.
    :param mailbox: Почтовый ящик для операции.
    :param interval: Интервал между операциями.
    :param followups: Отправитель повторных писем или None для отключения отправки.
    """
    failures = 0
    while True:
        try:
            if role == "inbox":
                delay = interval if await receive_once(store, mailbox, followups) else 0
            else:
                await deliver_once(store, mailbox)
                delay = 2
            failures = 0
        except (ImapReadError, OSError, imaplib.IMAP4.error) as error:
            failures += 1
            delay = retry_delay(failures)
            log.warning("Сбой %s (%s), повтор через %s с", role, type(error).__name__, delay)
        await asyncio.sleep(delay)


async def heartbeat(session: AsyncSession) -> None:
    """Останавливает группу задач при потере подключения с блокировкой роли.

    :param session: Сессия базы данных для текущей операции.
    """
    while True:
        await asyncio.sleep(2)
        await session.execute(select(1))


async def run_role(
    container: AsyncContainer,
    work_scope: AsyncContainer,
    role: str,
    lock: AsyncSession,
) -> None:
    """Восстанавливает только задания своей роли под блокировкой ящика.

    :param container: Контейнер зависимостей процесса.
    :param work_scope: Область жизни зависимостей задания.
    :param role: Роль пользователя.
    :param lock: Сессия базы данных для текущей операции.
    """

    @asynccontextmanager
    async def open_store() -> AsyncIterator[MailStore]:
        """Открывает короткую сессию для одного задания или проверки отмены.

        :yields: Хранилище на время работы с сессией.
        """
        async with container() as scope:
            yield await scope.get(MailStore)

    store = await work_scope.get(MailStore)
    await store.ensure_cursor()
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(heartbeat(lock))
        if role == "reports":
            reports = await container.get(TelegramReports)
            tasks.create_task(reports.run())
            tasks.create_task(reports.poll_claims())
            tasks.create_task(reports.sync_loop())
            return
        mailbox = await container.get(Mailbox)
        validity, _ = await store.cursor()
        if role == "search":
            while validity is None:
                await asyncio.sleep(2)
                validity, _ = await store.cursor()
            await store.recover_processing(validity)
            processing = await container.get(MailProcessing)
            tasks.create_task(search_pool(open_store, validity, mailbox, processing))
            return
        followups = None
        if role == "inbox":
            followups = await work_scope.get(FollowupSender)
            await recover_feedback(store.session, store.mailbox)
            if validity is not None:
                tasks.create_task(_restore_on_start(open_store, mailbox, validity))
        else:
            await store.recover_sending()
        settings = await container.get(Settings)
        tasks.create_task(
            transport_loop(role, store, mailbox, settings.mail_poll_interval_seconds, followups),
        )


async def main(role: str) -> None:
    """Исключает смешивание единого и раздельного режимов и повторный запуск роли.

    :param role: Роль пользователя.
    :raises StateConflict: Уже запущен несовместимый почтовый процесс.
    """
    container = make_async_container(ApplicationProvider(), MailWorkerProvider())
    try:
        async with container() as lock_scope, container() as scope:
            lock = await lock_scope.get(AsyncSession)
            store = await scope.get(MailStore)
            key = "ast-mail-worker:" + store.mailbox
            shared = func.hashtextextended(key, 0)
            exclusive = func.hashtextextended(f"{key}:{role}", 0)
            if not await lock.scalar(select(func.pg_try_advisory_lock_shared(shared))):
                raise StateConflict("Уже работает единый почтовый воркер")
            try:
                if not await lock.scalar(select(func.pg_try_advisory_lock(exclusive))):
                    raise StateConflict(f"Уже работает почтовый процесс {role}")
                try:
                    log.info("Запуск почтового процесса %s", role)
                    await run_role(container, scope, role, lock)
                finally:
                    if lock.is_active:
                        await lock.execute(select(func.pg_advisory_unlock(exclusive)))
            finally:
                if lock.is_active:
                    await lock.execute(select(func.pg_advisory_unlock_shared(shared)))
    finally:
        await container.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("inbox", "search", "delivery", "reports"))
    selected = parser.parse_args().role
    configure_logging(f"mail-{selected}")
    asyncio.run(main(selected))
