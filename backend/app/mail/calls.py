"""Доставка задач на звонок в рабочую группу после проверки входящих писем."""

from datetime import datetime
from html import escape

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.calls import WorkHours
from app.infra.models import MailFeedback, MailMessage
from app.infra.telegram import TelegramBot, TelegramUnavailable


def call_text(
    task: MailFeedback,
    vehicle: str,
    sent: datetime,
    hours: WorkHours,
) -> str:
    """Показывает срок звонка без публикации текста переписки.

    :param task: Задача звонка по заявке.
    :param vehicle: Обозначение автомобиля.
    :param sent: Время отправки письма.
    :param hours: Рабочий календарь.
    :returns: Текст уведомления о звонке.
    """
    return (
        "📞 <b>Необходимо позвонить</b>\n"
        f"{escape(vehicle[:180])}\n"
        f"КП отправлено {sent.astimezone(hours.zone):%d.%m в %H:%M}\n"
        f"Срок звонка {task.due_at.astimezone(hours.zone):%d.%m в %H:%M}"
    )


async def deliver_call(
    session: AsyncSession,
    bot: TelegramBot,
    mailbox: str,
    chat: str,
    hours: WorkHours,
    now: datetime,
    *,
    reminders_enabled: bool,
) -> bool:
    """Под блокировкой заявки публикует одну задачу или обновляет кнопки предыдущей.

    :param session: Сессия базы данных для текущей операции.
    :param bot: Клиент Telegram Bot API.
    :param mailbox: Почтовый ящик для операции.
    :param chat: Адрес чата уведомлений.
    :param hours: Рабочий календарь.
    :param now: Момент, относительно которого выполняется проверка.
    :param reminders_enabled: Включены ли напоминания.
    :returns: True, если уведомление обработано.
    :raises TelegramUnavailable: Сервис Telegram недоступен.
    """
    f = MailFeedback
    states = ("call_ready",) if reminders_enabled else ("call_pending", "call_ready")
    row = (
        await session.execute(
            select(f, MailMessage.offer_vehicle, MailMessage.subject, MailMessage.sent_at)
            .join(
                MailMessage,
                (MailMessage.mailbox == f.mailbox) & (MailMessage.message_id == f.request_id),
            )
            .where(
                f.mailbox == mailbox,
                f.call_chat == chat,
                f.telegram_message_id.is_not(None),
                or_(f.state.in_(states), f.call_dirty),
            )
            .order_by(f.updated_at, f.request_id)
            .limit(1)
            .with_for_update(of=f, skip_locked=True),
        )
    ).first()
    if row is None:
        return False
    task, vehicle, subject, sent = row
    task.updated_at = now
    if not reminders_enabled and task.state in states:
        task.state = "claim_only"
    if task.call_dirty and task.call_message_id is not None:
        label = {
            "claim_only": "Напоминания о звонках отключены",
            "cancelled": "Ответ получен · звонок отменён",
            "called": "Позвонили",
            "call_open": f"В работе · {task.assignee_name}",
        }.get(task.state, f"Перенесено на {task.due_at.astimezone(hours.zone):%d.%m %H:%M}")
        await bot.update_call(chat, task.call_message_id, label, task.state == "call_open")
        if task.state != "call_open":
            task.call_message_id = None
        task.call_dirty = False
    elif reminders_enabled and task.state == "call_ready":
        message_id = await bot.send(
            chat,
            call_text(task, vehicle or subject or "Заявка", sent or task.updated_at, hours),
            reply_to=task.telegram_message_id,
            call_owner=task.assignee_name or "",
        )
        if message_id is None:
            raise TelegramUnavailable()
        task.call_message_id = message_id
        task.state = "call_open"
    return True
