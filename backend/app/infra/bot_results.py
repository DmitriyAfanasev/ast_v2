"""Доставка готовых PDF независимо от времени жизни вебхука."""

import asyncio
import logging

from dishka import AsyncContainer
from sqlalchemy.exc import SQLAlchemyError

from app.accounts.bot_views import card
from app.accounts.channels import Accounts
from app.infra.bot_delivery import BotDelivery, DeliveryFailed
from app.infra.bot_state import BotState, Pending
from app.infra.channels import ChannelStore
from app.quotes.models import Status
from app.quotes.ports import Files
from app.quotes.user_ports import UserQuotes

log = logging.getLogger(__name__)


async def deliver(scope: AsyncContainer, item: Pending) -> None:
    """Повторно сверяет владельца, блокировку и доступ к файлу перед отправкой."""
    await send_document(
        item,
        await scope.get(ChannelStore),
        await scope.get(UserQuotes),
        await scope.get(Files),
        await scope.get(BotDelivery),
    )


async def send_document(
    item: Pending,
    accounts: Accounts,
    repo: UserQuotes,
    files: Files,
    delivery: BotDelivery,
) -> None:
    """Отправляет результат только при сохранении привязки и принадлежности заявки."""
    member = await accounts.member(item.chat)
    if not member or member.id != item.owner:
        return
    found = await repo.get_many_for_user(item.owner, [item.quote])
    if not found:
        return
    q = found[0]
    pdf = None
    if q.status == Status.READY and q.result_key:
        pdf = await files.read(q.result_key)
    elif q.status != Status.FAILED:
        return
    if not delivery.allowed(item.chat):
        return
    if not delivery.credentials(item.chat.provider)[1]:
        raise DeliveryFailed
    await asyncio.to_thread(delivery.send, item.chat, card(q, pdf))


async def dispatch(scope: AsyncContainer) -> bool:
    """Изолирует сбой одной доставки и ограничивает число попыток тремя."""
    state = await scope.get(BotState)
    item = await state.claim()
    if not item:
        return False
    try:
        await deliver(scope, item)
    except (OSError, DeliveryFailed):
        if item.attempts < 3:
            log.warning("Повтор доставки КП %s после попытки %s", item.quote, item.attempts)
            return True
        log.error("Не удалось доставить КП %s после трёх попыток", item.quote)
    except Exception:
        log.exception("Ошибка доставки КП %s", item.quote)
        if item.attempts < 3:
            return True
    await state.finish(item)
    return True


async def send_results(container: AsyncContainer) -> None:
    """Выбирает завершённые заявки отдельными сессиями с блокировкой SKIP LOCKED."""
    while True:
        try:
            async with container() as scope:
                found = await dispatch(scope)
        except SQLAlchemyError:
            log.exception("Ошибка чтения очереди личных ботов")
            await asyncio.sleep(30)
        else:
            await asyncio.sleep(0.25 if found else 5)
