"""Планирование и доставка уведомлений под блокировкой почтового воркера."""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta, tzinfo
from hashlib import sha256
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from pydantic import JsonValue, SecretStr, ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.calls import WorkHours, apply_action
from app.domain.followups import FollowupPolicy
from app.infra.bot_updates import Update
from app.infra.models import MailFeedback, MailMessage, TelegramOutbox
from app.infra.telegram import (
    OfferKeyboard,
    TelegramBot,
    TelegramDocumentRejected,
    TelegramUnavailable,
    telegram_target,
)
from app.infra.telegram_call_list import TelegramCallList
from app.infra.telegram_followup import TelegramOfferHistory, TelegramOfferState
from app.mail.calls import deliver_call
from app.mail.followup_report import followup_report
from app.mail.reports import ReportRow, daily_report

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CabinetRelay:
    """Передаёт API только команду из личного чата с идентификатором события."""

    base_url: str
    secret: SecretStr
    user_id: int | None = None

    async def forward(self, client: httpx.AsyncClient, item: dict[str, JsonValue]) -> None:
        """Не пересылает профиль, цитаты, вложения и исходный текст сообщения с кнопками."""
        try:
            update = Update.model_validate(item)
        except ValidationError:
            return
        parsed = update.parse("telegram")
        if not parsed:
            return
        chat, _, command = parsed
        if self.user_id is not None and chat.subject != self.user_id:
            return
        author = {"id": chat.subject}
        peer = {"id": chat.subject, "type": "private"}
        data: dict[str, object] = {"update_id": update.update_id}
        if update.callback_query:
            data["callback_query"] = {
                "id": update.callback_query.id,
                "from": author,
                "message": {"chat": peer},
                "data": command,
            }
        else:
            data["message"] = {"from": author, "chat": peer, "text": command}
        response = await client.post(
            self.base_url + "/api/auth/bots/telegram",
            headers={"X-Telegram-Bot-Api-Secret-Token": self.secret.get_secret_value()},
            json=data,
            timeout=65,
        )
        response.raise_for_status()


@dataclass(frozen=True)
class TelegramReports:
    """Обслуживает очередь одного ящика и одного внутреннего чата.

    :ivar sessions: Фабрика сессий базы данных.
    :ivar bot: Клиент Telegram Bot API.
    :ivar mailbox: Почтовый ящик для операции.
    :ivar chat: Адрес чата уведомлений.
    :ivar report_time: Время отчёта.
    :ivar timezone: Часовой пояс расчёта.
    :ivar work_hours: Рабочий календарь.
    :ivar call_reminders_enabled: Включены ли напоминания о звонках.
    :ivar followups: Правила повторных обращений.
    :ivar _shown: Последние клавиатуры по идентификаторам сообщений.
    :ivar _retry: Сроки следующей попытки обновления по сообщениям.
    """

    sessions: async_sessionmaker[AsyncSession]
    bot: TelegramBot
    mailbox: str
    chat: str
    report_time: time
    timezone: str
    work_hours: WorkHours = WorkHours()
    call_reminders_enabled: bool = False
    followups: FollowupPolicy = FollowupPolicy()
    cabinet: CabinetRelay | None = None
    _shown: dict[int, OfferKeyboard] = field(default_factory=dict, init=False, compare=False)
    _retry: dict[int, datetime] = field(default_factory=dict, init=False, compare=False)

    @property
    def offers(self) -> TelegramOfferHistory:
        """Использует тот же календарь и область отправки, что и воркер сопровождения.

        :returns: История предложений для Telegram.
        """
        return TelegramOfferHistory(self.mailbox, self.chat, self.followups, self.work_hours)

    def _keyboard(self, state: TelegramOfferState) -> OfferKeyboard:
        """Сохраняет кнопку ответственного при смене статуса сопровождения.

        :param state: Текущее состояние операции.
        :returns: Кнопки управления предложением.
        """
        return OfferKeyboard(
            self._owner_label(state.owner, state.assigned_at),
            state.progress.labels(),
        )

    def _owner_label(self, owner: str | None, assigned_at: datetime | None) -> str:
        """Отображает время закрепления заявки в часовом поясе отчёта.

        :param owner: Владелец записи.
        :param assigned_at: Момент назначения ответственного.
        :returns: Подпись ответственного.
        """
        if not owner:
            return "Взять в работу"
        if not assigned_at:
            return f"В работе: {owner}"
        zone: tzinfo
        try:
            zone = ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError):
            zone = UTC
        return f"В работе: {owner[:34]} · {assigned_at.astimezone(zone):%d.%m.%Y %H:%M}"

    async def sync_offers(self, now: datetime) -> None:
        """Сверяет кнопки без блокировок почты. Перезапуск лишь повторяет установку разметки.

        :param now: Момент, относительно которого выполняется проверка.
        """
        async with self.sessions() as session:
            states = await self.offers.read(session)
        for state in states:
            mid = state.message_id
            if not mid or self._retry.get(mid, now) > now:
                continue
            keyboard = self._keyboard(state)
            if self._shown.get(mid) == keyboard:
                continue
            try:
                await self.bot.update_offer(self.chat, mid, keyboard)
            except TelegramUnavailable as error:
                self._retry[mid] = now + timedelta(seconds=error.retry_after)
                log.warning("Не удалось обновить сопровождение Telegram, сообщение %s", mid)
            else:
                self._shown[mid] = keyboard
                self._retry.pop(mid, None)
                log.info("Обновлены кнопки КП UID %s, Telegram %s", state.progress.uid, mid)
            await asyncio.sleep(1)

    async def schedule(self, now: datetime) -> None:
        """Фиксирует срез на момент запуска один раз за местную дату, включая поздние заявки.

        :param now: Момент, относительно которого выполняется проверка.
        """
        if now.time() < self.report_time:
            return
        day = now.date()
        start = datetime.combine(day, time.min, tzinfo=now.tzinfo)
        q = TelegramOutbox
        async with self.sessions.begin() as session:
            previous = (
                await session.execute(
                    select(q.report_day, q.created_at)
                    .where(
                        q.mailbox == self.mailbox,
                        q.chat_id == self.chat,
                        q.report_day.in_([day, day - timedelta(days=1)]),
                    )
                    .order_by(q.report_day.desc())
                    .limit(1),
                )
            ).first()
            if previous:
                if previous.report_day == day:
                    return
                start = previous.created_at
            m = MailMessage
            records = await session.execute(
                select(
                    m.uid,
                    m.subject,
                    m.status,
                    m.offer_vehicle,
                    m.offer_price_rub,
                    m.listing_url,
                    m.received_at,
                    m.search_summary,
                    m.listing_price_rub,
                    m.listing_city,
                )
                .where(
                    m.mailbox == self.mailbox,
                    m.category == "request",
                    m.received_at >= start,
                    m.received_at < now,
                )
                .order_by(m.received_at, m.uid),
            )
            rows = [
                ReportRow(
                    record.uid,
                    record.subject,
                    record.status,
                    record.offer_vehicle,
                    record.offer_price_rub,
                    record.listing_url,
                    record.received_at,
                    search_summary=record.search_summary,
                    listing_price_rub=record.listing_price_rub,
                    listing_city=record.listing_city,
                )
                for record in records
            ]
            parts = daily_report(rows, now)
            parts.extend(
                await followup_report(
                    session, self.mailbox, self.followups, start, now, chat=self.chat,
                ),
            )
            await session.execute(
                insert(q)
                .values(
                    mailbox=self.mailbox,
                    chat_id=self.chat,
                    report_day=day,
                    created_at=now,
                    parts=parts,
                )
                .on_conflict_do_nothing(),
            )
            log.info("Сводка Telegram за %s поставлена в очередь, заявок %s", day, len(rows))

    async def _send_part(self, session: AsyncSession, entry: TelegramOutbox) -> int | None:
        """Прикладывает сохранённое КП только к первой части уведомления своего ящика.

        :param session: Сессия базы данных для текущей операции.
        :param entry: Обрабатываемая запись.
        :returns: Идентификатор сообщения, если есть, иначе None.
        """
        assert entry.parts
        text = entry.parts[0]
        keyboard = None
        if entry.pdf_message_id is not None:
            states = await self.offers.read(session, request_id=entry.pdf_message_id)
            keyboard = self._keyboard(states[0]) if states else None
            pdf = await session.scalar(
                select(MailMessage.response_pdf).where(
                    MailMessage.mailbox == entry.mailbox,
                    MailMessage.message_id == entry.pdf_message_id,
                ),
            )
            if pdf:
                try:
                    return await self.bot.send(
                        self.chat, text, pdf=pdf, claim_button=True, offer_keyboard=keyboard,
                    )
                except TelegramDocumentRejected:
                    log.warning("Telegram отклонил PDF уведомления %s", entry.id)
            else:
                log.warning("Нет PDF в истории для уведомления %s", entry.id)
            text += "\nНе удалось прикрепить PDF."
        reply_to = None
        if entry.reply_to_request_id:
            reply_to = await session.scalar(
                select(MailFeedback.telegram_message_id).where(
                    MailFeedback.mailbox == entry.mailbox,
                    MailFeedback.request_id == entry.reply_to_request_id,
                )
            )
        return await self.bot.send(
            self.chat,
            text,
            rich=entry.report_day is not None,
            reply_to=reply_to,
            claim_button=entry.pdf_message_id is not None,
            offer_keyboard=keyboard,
        )

    async def deliver(self, now: datetime) -> int:
        """Отправляет одну часть и возвращает паузу до следующей попытки в секундах.

        :param now: Момент, относительно которого выполняется проверка.
        :returns: Пауза до следующей попытки в секундах.
        """
        if self.chat and self.followups.enabled(self.mailbox):
            morning = TelegramCallList(
                self.sessions, self.bot, self.followups, self.chat, self.work_hours,
            )
            try:
                if await morning.deliver(now):
                    return 4
            except TelegramUnavailable as error:
                log.warning("Не удалось опубликовать список звонков за %s", now.date())
                return error.retry_after
        q = TelegramOutbox
        async with self.sessions.begin() as session:
            entry = await session.scalar(
                select(q)
                .where(
                    q.mailbox == self.mailbox,
                    q.chat_id == self.chat,
                    q.parts.is_not(None),
                    q.next_attempt <= now,
                )
                .order_by(q.next_attempt, q.id)
                .limit(1)
                .with_for_update(skip_locked=True),
            )
            if entry is None or not entry.parts:
                try:
                    delivered = await deliver_call(
                        session, self.bot, self.mailbox, self.chat, self.work_hours, now,
                        reminders_enabled=(
                            self.call_reminders_enabled and not self.followups.enabled(self.mailbox)
                        ),
                    )
                except TelegramUnavailable as error:
                    log.warning("Не удалось обновить задачу звонка в группе Telegram")
                    return error.retry_after
                return 4 if delivered else 5
            if entry.reply_to_request_id:
                parent = await session.scalar(
                    select(q.id)
                    .where(
                        q.mailbox == entry.mailbox,
                        q.chat_id == entry.chat_id,
                        q.pdf_message_id == entry.reply_to_request_id,
                        q.parts.is_not(None),
                    )
                    .limit(1)
                )
                if parent is not None:
                    entry.next_attempt = now + timedelta(seconds=15)
                    return 4
            try:
                sent_id = await self._send_part(session, entry)
            except TelegramUnavailable as error:
                entry.next_attempt = now + timedelta(seconds=error.retry_after)
                log.warning(
                    "Telegram не подтвердил сообщение %s, повтор через %s с",
                    entry.id,
                    error.retry_after,
                )
                return min(60, error.retry_after)
            if entry.pdf_message_id and sent_id is not None:
                await session.execute(
                    update(MailFeedback)
                    .where(
                        MailFeedback.mailbox == entry.mailbox,
                        MailFeedback.request_id == entry.pdf_message_id,
                    )
                    .values(telegram_message_id=sent_id)
                )
            if len(entry.parts) > 1:
                entry.parts = entry.parts[1:]
                entry.pdf_message_id = None
            elif entry.report_day:
                entry.parts = None
            else:
                await session.delete(entry)
            log.info("Отправлено сообщение Telegram %s", entry.id)
            return 4

    async def handle_claim(self, callback: dict[str, JsonValue]) -> None:
        """Атомарно закрепляет заявку и сообщает результат нажатия в Telegram.

        :param callback: Обработчик события.
        """
        message = callback.get("message")
        user = callback.get("from")
        callback_id = callback.get("id")
        if (
            not isinstance(message, dict)
            or not isinstance(user, dict)
            or not isinstance(callback_id, str)
        ):
            return
        chat = message.get("chat")
        if not isinstance(chat, dict) or chat.get("type") not in ("group", "supergroup"):
            return
        target = telegram_target(self.chat)
        chat_id = chat.get("id")
        username = chat.get("username")
        if str(chat_id) != target.chat_id and (
            not isinstance(username, str) or "@" + username.casefold() != target.chat_id.casefold()
        ):
            return
        if target.thread_id is not None and message.get("message_thread_id") != target.thread_id:
            return
        message_id, user_id = message.get("message_id"), user.get("id")
        if type(message_id) is not int or type(user_id) is not int or user.get("is_bot") is True:
            return
        name_parts = [user.get("first_name"), user.get("last_name")]
        name = " ".join(part for part in name_parts if isinstance(part, str)).strip()[:200]
        username = user.get("username")
        if isinstance(username, str) and username:
            name = f"{name} (@{username})".strip()
        name = name or f"ID {user_id}"
        action = callback.get("data", "claim")
        if not isinstance(action, str) or action not in ("claim", "called", "postpone", "followup"):
            return
        endpoint = f"https://api.telegram.org/bot{self.bot.token.get_secret_value()}"
        if action == "followup":
            async with self.sessions() as session:
                states = await self.offers.read(session, message_id=message_id)
            detail = states[0].progress.popup() if states else "Сопровождение недоступно."
            await self.bot.client.post(
                f"{endpoint}/answerCallbackQuery",
                json={"callback_query_id": callback_id, "text": detail, "show_alert": True},
            )
            return
        async with self.sessions.begin() as session:
            f = MailFeedback
            match = f.call_message_id == message_id
            if action == "claim":
                match = match | (f.telegram_message_id == message_id)
            feedback = await session.scalar(
                select(f)
                .where(
                    f.mailbox == self.mailbox,
                    (f.call_chat == self.chat) | f.call_chat.is_(None),
                    match,
                )
                .with_for_update(),
            )
            if feedback is None:
                result = "Заявка не найдена."
            elif action == "postpone" and not self.call_reminders_enabled:
                result = "Напоминания о звонках временно отключены."
            else:
                result = apply_action(
                    feedback, action, user_id, name, datetime.now(UTC), self.work_hours,
                )
            owner = feedback.assignee_name if feedback else None
            assigned_at = feedback.assigned_at if feedback else None
            original_id = feedback.telegram_message_id if feedback else None
            states = (
                await self.offers.read(session, message_id=original_id)
                if owner and original_id else []
            )
        await self.bot.client.post(
            f"{endpoint}/answerCallbackQuery",
            json={
                "callback_query_id": callback_id,
                "text": result,
                "show_alert": True,
            },
        )
        if owner and original_id:
            keyboard = OfferKeyboard(
                self._owner_label(owner, assigned_at),
                states[0].progress.labels() if states else (),
            )
            await self.bot.client.post(
                f"{endpoint}/editMessageReplyMarkup",
                json={
                    "chat_id": chat_id,
                    "message_id": original_id,
                    "reply_markup": keyboard.markup(),
                },
            )

    async def sync_loop(self) -> None:
        """Обновляет статусы отдельно от доставки КП и суточных отчётов."""
        if not self.chat or not self.followups.enabled(self.mailbox):
            return
        while True:
            try:
                await self.sync_offers(datetime.now(UTC))
            except Exception:
                log.exception("Сбой сверки статусов Telegram, повтор через 30 секунд")
            await asyncio.sleep(30)

    async def handle_update(self, item: dict[str, JsonValue]) -> None:
        """Разделяет служебные действия в группах и команды личного кабинета."""
        callback = item.get("callback_query")
        if isinstance(callback, dict):
            message = callback.get("message")
            chat = message.get("chat") if isinstance(message, dict) else None
            if isinstance(chat, dict) and chat.get("type") in ("group", "supergroup"):
                if self.chat:
                    await self.handle_claim(callback)
                return
        if self.cabinet:
            try:
                await self.cabinet.forward(self.bot.client, item)
            except httpx.HTTPError as error:
                status = (
                    error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None
                )
                log.error(
                    "Не удалось передать личное событие %s в кабинет (%s, HTTP %s)",
                    item.get("update_id"),
                    type(error).__name__,
                    status,
                )

    async def poll_claims(self) -> None:
        """Принимает нажатия одним процессом на токен, пока доступна блокировка БД.

        :raises TelegramUnavailable: Сервис Telegram недоступен.
        """
        if not self.chat and not self.cabinet:
            return
        updates = ["callback_query"]
        if self.cabinet:
            updates.append("message")
        endpoint = f"https://api.telegram.org/bot{self.bot.token.get_secret_value()}"
        async with self.sessions() as lock_session:
            key = (
                "ast-telegram-updates:"
                + sha256(self.bot.token.get_secret_value().encode()).hexdigest()
            )
            while True:
                locked = False
                try:
                    locked = (
                        await lock_session.scalar(
                            select(func.pg_try_advisory_lock(func.hashtextextended(key, 0)))
                        )
                    ) is True
                    if not locked:
                        await asyncio.sleep(15)
                        continue
                    offset = 0
                    while True:
                        await lock_session.execute(select(1))
                        response = await self.bot.client.post(
                            f"{endpoint}/getUpdates",
                            json={
                                "offset": offset,
                                "timeout": 20,
                                "allowed_updates": updates,
                            },
                            timeout=30,
                        )
                        response.raise_for_status()
                        payload = response.json()
                        if not isinstance(payload, dict) or payload.get("ok") is not True:
                            raise TelegramUnavailable()
                        for item in payload.get("result", []):
                            if not isinstance(item, dict) or type(item.get("update_id")) is not int:
                                continue
                            await self.handle_update(item)
                            offset = item["update_id"] + 1
                except asyncio.CancelledError:
                    raise
                except httpx.HTTPError as error:
                    status = (
                        error.response.status_code
                        if isinstance(error, httpx.HTTPStatusError)
                        else None
                    )
                    if status == 409:
                        log.warning(
                            "Конфликт Telegram HTTP 409. Проверьте другой getUpdates и вебхук",
                        )
                    else:
                        log.warning(
                            "Не удалось получить или подтвердить действие Telegram (%s, HTTP %s)",
                            type(error).__name__,
                            status,
                        )
                    await asyncio.sleep(15)
                except Exception:
                    log.exception("Сбой при обработке действий Telegram")
                    await asyncio.sleep(15)
                finally:
                    await lock_session.rollback()
                    if locked:
                        await lock_session.execute(
                            select(func.pg_advisory_unlock(func.hashtextextended(key, 0)))
                        )
                        await lock_session.commit()

    async def run(self) -> None:
        """Обрабатывает уведомления независимо от долгого поиска и сбоев почтового ящика."""
        if not self.chat:
            return
        try:
            zone = ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError):
            log.error("Неизвестный часовой пояс отчётов Telegram, сводка отключена")
            zone = None
        scheduled = None
        while True:
            now = datetime.now(zone) if zone else datetime.now().astimezone()
            delay = 30
            try:
                if zone and now.time() >= self.report_time and scheduled != now.date():
                    await self.schedule(now)
                    scheduled = now.date()
                delay = await self.deliver(now)
            except Exception:
                log.exception("Сбой обработки очереди Telegram, повтор через %s с", delay)
            await asyncio.sleep(delay)
