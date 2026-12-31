"""Ручная остановка сопровождения или согласованная пауза по номеру из сводки."""

import argparse
import asyncio
from datetime import UTC, datetime

from dishka import make_async_container
from sqlalchemy import select

from app.domain.errors import StateConflict
from app.infra.container import ApplicationProvider
from app.infra.models import MailFeedback, MailMessage
from app.mail.store import MailStore

ACTIONS = ("closed", "declined", "agreed", "mismatch", "pause")


async def set_action(
    store: MailStore,
    validity: int,
    uid: int,
    action: str,
) -> None:
    """Блокирует сопровождение, пауза сдвигает список звонков и не открывает заявку.

    :param store: Хранилище состояния почтового ящика.
    :param validity: Поколение ящика IMAP (UIDVALIDITY).
    :param uid: Номер письма в текущем поколении ящика.
    :param action: Действие оператора.
    :raises ValueError: Неизвестное действие сопровождения.
    :raises StateConflict: Нет отправленного КП или состояние отправки не допускает действие.
    """
    if action not in ACTIONS:
        raise ValueError("Неизвестное действие сопровождения")
    f, m = MailFeedback, MailMessage
    async with store.session.begin():
        entry = (
            await store.session.scalars(
                select(f)
                .join(m, (m.mailbox == f.mailbox) & (m.message_id == f.request_id))
                .where(f.mailbox == store.mailbox, m.validity == validity, m.uid == uid)
                .with_for_update(of=f)
                .execution_options(populate_existing=True),
            )
        ).one_or_none()
        if not entry:
            raise StateConflict("Нет отправленного КП с таким номером")
        if (entry.first_id and not entry.first_at) or (entry.second_id and not entry.second_at):
            raise StateConflict("Отправка уже начата или не подтверждена. Проверьте ящик.")
        if action == "pause":
            if (
                entry.stop_reason or entry.response_id or entry.second_id
                or entry.state in ("list_sending", "listed")
            ):
                raise StateConflict("Продолжение сопровождения недоступно")
            entry.pause = True
            if entry.state == "list_ready":
                entry.state = "claim_only"
        elif action != entry.stop_reason:
            entry.stop_reason = action
            entry.stopped_at = datetime.now(UTC)


async def main(validity: int, uid: int, action: str) -> None:
    """Применяет действие к заявке настроенного ящика без обращения к SMTP.

    :param validity: Поколение ящика IMAP (UIDVALIDITY).
    :param uid: Номер письма в текущем поколении ящика.
    :param action: Действие оператора.
    """
    container = make_async_container(ApplicationProvider())
    try:
        async with container() as scope:
            await set_action(await scope.get(MailStore), validity, uid, action)
    finally:
        await container.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("validity", type=int)
    parser.add_argument("uid", type=int)
    parser.add_argument("action", choices=ACTIONS)
    args = parser.parse_args()
    asyncio.run(main(args.validity, args.uid, args.action))
