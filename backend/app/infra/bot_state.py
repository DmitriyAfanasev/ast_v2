"""Состояние диалога и отложенные ответы личных ботов в PostgreSQL."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts.bot_views import Connections, Step
from app.accounts.channels import Chat
from app.infra.channels import Channel, Code
from app.infra.models import Session, User


@dataclass(frozen=True)
class Pending:
    """Закрепляет доставку за исходной привязкой."""

    chat: Chat
    owner: UUID
    quote: UUID
    attempts: int


class BotState:
    """Не держит транзакцию при запросах к мессенджеру."""

    def __init__(self, db: AsyncSession) -> None:
        """Получает сессию текущей операции."""
        self.db = db

    async def connections(self, uid: UUID) -> Connections:
        """Читает только подтверждённый адрес и связанные каналы."""
        async with self.db.begin():
            email = await self.db.scalar(
                select(User.email).where(User.id == uid, User.email_confirmed, User.active),
            )
            names = await self.db.scalars(select(Channel.provider).where(Channel.user_id == uid))
            return Connections(email, frozenset(names))

    async def unlink(self, chat: Chat, uid: UUID) -> bool:
        """Отключает только другой бот и отзывает сессии и коды владельца."""
        async with self.db.begin():
            current = await self.db.scalar(
                select(Channel)
                .where(
                    Channel.provider == chat.provider,
                    Channel.subject == chat.subject,
                    Channel.user_id == uid,
                )
                .with_for_update(),
            )
            if not current:
                return False
            removed = await self.db.scalar(
                delete(Channel)
                .where(Channel.user_id == uid, Channel.provider != chat.provider)
                .returning(Channel.subject),
            )
            if not removed:
                return False
            await self.db.execute(delete(Session).where(Session.user_id == uid))
            await self.db.execute(delete(Code).where(Code.user_id == uid))
            await self.db.execute(
                text("DELETE FROM bot_results WHERE owner_id=:uid AND provider<>:p"),
                {"uid": uid, "p": chat.provider},
            )
            return True

    async def email_input(self, chat: Chat, uid: UUID | None) -> str | None:
        """Забирает ожидаемый адрес или код, оставляя другие шаги кабинету."""
        async with self.db.begin():
            return await self.db.scalar(
                text("""
                DELETE FROM bot_steps WHERE provider=:p AND subject=:s AND expires>now()
                    AND owner_id IS NOT DISTINCT FROM CAST(:uid AS uuid)
                    AND action IN ('/email','/merge','/confirm','/merge_confirm') RETURNING action
            """),
                {"p": chat.provider, "s": chat.subject, "uid": uid},
            )

    async def take(self, chat: Chat, uid: UUID | None) -> Step | None:
        """Однократно читает шаг, только если владелец не сменился."""
        async with self.db.begin():
            row = (
                await self.db.execute(
                    text("""
                DELETE FROM bot_steps WHERE provider=:p AND subject=:s
                RETURNING action, argument, expires>now() AS fresh, owner_id
            """),
                    {"p": chat.provider, "s": chat.subject},
                )
            ).first()
            return (
                Step(row.action, row.argument)
                if row and row.fresh and row.owner_id == uid
                else None
            )

    async def wait(
        self,
        chat: Chat,
        uid: UUID | None,
        step: Step,
    ) -> None:
        """Оставляет один ожидаемый ответ на пятнадцать минут."""
        async with self.db.begin():
            await self.db.execute(text("DELETE FROM bot_steps WHERE expires<=now()"))
            await self.db.execute(
                text("""
                INSERT INTO bot_steps(provider,subject,owner_id,action,argument)
                VALUES (:p,:s,:u,:a,:v)
                ON CONFLICT(provider,subject) DO UPDATE SET owner_id=excluded.owner_id,
                    action=excluded.action,argument=excluded.argument,expires=excluded.expires
            """),
                {
                    "p": chat.provider,
                    "s": chat.subject,
                    "u": uid,
                    "a": step.action,
                    "v": step.argument,
                },
            )

    async def watch(
        self,
        chat: Chat,
        uid: UUID,
        quote: UUID,
    ) -> None:
        """Запоминает получателя новой заявки или её повтора."""
        async with self.db.begin():
            await self.db.execute(
                text("""
                INSERT INTO bot_results(provider,subject,owner_id,quote_id) VALUES (:p,:s,:u,:q)
                ON CONFLICT(quote_id) DO UPDATE SET due=now(),attempts=0,
                    provider=excluded.provider,subject=excluded.subject,owner_id=excluded.owner_id
            """),
                {"p": chat.provider, "s": chat.subject, "u": uid, "q": quote},
            )

    async def claim(self) -> Pending | None:
        """Резервирует завершённую заявку, позволяя повтор после сбоя процесса."""
        async with self.db.begin():
            row = (
                await self.db.execute(
                    text("""
                UPDATE bot_results SET due=now()+interval '3 minutes',attempts=attempts+1
                WHERE quote_id=(
                    SELECT r.quote_id FROM bot_results r JOIN quotes q ON q.id=r.quote_id
                    WHERE r.due<=now() AND q.status IN ('ready','failed')
                    ORDER BY r.due LIMIT 1 FOR UPDATE OF r SKIP LOCKED
                ) RETURNING *
            """),
                )
            ).first()
            if not row:
                return None
            return Pending(
                Chat(row.provider, row.subject),
                row.owner_id,
                row.quote_id,
                row.attempts,
            )

    async def finish(self, item: Pending) -> None:
        """Не снимает новую подписку при одновременном повторе заявки."""
        async with self.db.begin():
            await self.db.execute(
                text("DELETE FROM bot_results WHERE quote_id=:q AND attempts=:a"),
                {"q": item.quote, "a": item.attempts},
            )
