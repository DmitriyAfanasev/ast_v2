"""Транзакции привязки личных чатов и обмена одноразовых кодов."""

import secrets
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import (
    delete,
    func,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts.channels import AccessEvent, Chat, Member
from app.core.security import session_hash
from app.infra.account_mail_quota import lock_mail_quota, reserve_mail_send
from app.infra.models import QuoteDailyUsage, QuoteOwner, Session, User, UserRole
from app.infra.models.access import AuthEvent, Channel, Code
from app.infra.session_tokens import issue_session


class ChannelStore:
    """Сериализует изменения аккаунта и не переносит занятые привязки."""

    def __init__(self, db: AsyncSession, daily_limit: int = 80) -> None:
        """Использует сессию текущего запроса."""
        self.db = db
        self.daily_limit = daily_limit

    async def recent(self, uid: UUID) -> list[AccessEvent]:
        """Возвращает последние 50 событий только для указанного владельца."""
        async with self.db.begin():
            events = await self.db.scalars(
                select(AuthEvent)
                .where(AuthEvent.user_id == uid)
                .order_by(AuthEvent.id.desc())
                .limit(50),
            )
            return [AccessEvent(e.action, e.method, e.created_at) for e in events]

    async def accept(self, provider: str, event: str) -> bool:
        """Подавляет повторную доставку события в течение суток."""
        async with self.db.begin():
            await self.db.execute(
                text("DELETE FROM auth_channel_events WHERE created < now() - interval '1 day'")
            )
            return bool(
                await self.db.scalar(
                    text(
                        "INSERT INTO auth_channel_events(provider,event_id) VALUES (:p,:e) "
                        "ON CONFLICT DO NOTHING RETURNING true"
                    ),
                    {"p": provider, "e": event},
                )
            )

    async def _owner(self, chat: Chat) -> User | None:
        """Блокирует владельца на время транзакции."""
        return await self.db.scalar(
            select(User)
            .join(Channel)
            .where(
                Channel.provider == chat.provider,
                Channel.subject == chat.subject,
            )
            .with_for_update()
        )

    async def member(self, chat: Chat) -> Member | None:
        """Проверяет доступ и роль непосредственно перед выполнением команды."""
        async with self.db.begin():
            user = await self._owner(chat)
            if not user or not user.active:
                return None
            return Member(user.id, await self.db.get(UserRole, (user.id, "admin")) is not None)

    async def _attach(
        self,
        chat: Chat,
        uid: UUID,
        *,
        registration: bool = False,
    ) -> bool:
        """Отклоняет конфликт по владельцу или внешнему идентификатору."""
        attached = await self.db.scalar(
            insert(Channel)
            .values(
                provider=chat.provider,
                subject=chat.subject,
                user_id=uid,
            )
            .on_conflict_do_nothing()
            .returning(Channel.user_id)
        )
        if attached is None:
            return False
        self.db.add(
            AuthEvent(
                user_id=uid,
                action="register" if registration else "link",
                method=chat.provider,
            ),
        )
        return True

    async def register(self, chat: Chat) -> bool:
        """Откатывает создание при конкурентном захвате того же канала."""
        async with self.db.begin():
            uid = uuid4()
            self.db.add(
                User(
                    id=uid, email=f"{chat.provider}-{uid}", password_hash="!", email_confirmed=False
                )
            )
            await self.db.flush()
            if await self._attach(chat, uid, registration=True):
                return True
            await self.db.rollback()
            return False

    async def issue(self, chat: Chat, purpose: str) -> str | None:
        """Выдаёт код входа или подключения другого бота."""
        async with self.db.begin():
            user = await self._owner(chat)
            if not user or not user.active:
                return None
            return await self._create(chat, purpose, user.id, None)

    async def email(
        self,
        chat: Chat,
        address: str,
        *,
        merge: bool = False,
    ) -> str | None:
        """Привязывает запрос к чату и адресу с ограничением частоты писем."""
        async with self.db.begin():
            await lock_mail_quota(self.db)
            recent = await self.db.scalar(
                select(func.count())
                .select_from(Code)
                .where(
                    Code.created > func.now() - timedelta(minutes=10),
                    (Code.address == address)
                    | ((Code.provider == chat.provider) & (Code.subject == chat.subject)),
                    Code.purpose.in_(("email", "merge")),
                )
            )
            if recent and recent >= 3:
                return None
            owner = await self._owner(chat)
            target = await self.db.scalar(select(User).where(User.email == address))
            if merge:
                if (
                    not owner
                    or not owner.active
                    or owner.email_confirmed
                    or not target
                    or not target.active
                    or not target.email_confirmed
                ):
                    return None
                return await self._create(chat, "merge", target.id, address)
            if owner:
                if target or not owner.active or owner.email_confirmed:
                    return None
                uid = owner.id
            elif target and target.active and target.email_confirmed:
                uid = target.id
            else:
                return None
            return await self._create(chat, "email", uid, address)

    async def _create(
        self,
        chat: Chat,
        purpose: str,
        uid: UUID,
        address: str | None,
    ) -> str:
        """Аннулирует предыдущий код того же назначения."""
        if purpose in ("email", "merge"):
            now: datetime = (
                await self.db.execute(select(func.clock_timestamp()))
            ).scalar_one()
            await reserve_mail_send(self.db, now, self.daily_limit)
        await self.db.execute(delete(Code).where(Code.created < func.now() - timedelta(days=1)))
        await self.db.execute(
            update(Code)
            .where(
                Code.provider == chat.provider,
                Code.subject == chat.subject,
                Code.purpose == purpose,
            )
            .values(used=True)
        )
        token = secrets.token_urlsafe(18)
        self.db.add(
            Code(
                digest=session_hash(token),
                provider=chat.provider,
                subject=chat.subject,
                user_id=uid,
                purpose=purpose,
                address=address,
            )
        )
        return token

    async def _take(self, token: str, purposes: tuple[str, ...]) -> Code | None:
        """Погашает действующий код ровно один раз."""
        return await self.db.scalar(
            update(Code)
            .where(
                Code.digest == session_hash(token),
                Code.purpose.in_(purposes),
                Code.used.is_(False),
                Code.created > func.now() - timedelta(minutes=5),
            )
            .values(used=True)
            .returning(Code)
        )

    async def login(self, token: str, old: str | None) -> str | None:
        """Выдаёт обычную сессию только действующему владельцу чата."""
        async with self.db.begin():
            code = await self._take(token, ("login",))
            if code and code.provider in ("telegram", "max"):
                chat = Chat("telegram" if code.provider == "telegram" else "max", code.subject)
                owner = await self._owner(chat)
                if owner and owner.active and owner.id == code.user_id:
                    return await issue_session(self.db, owner.id, old, chat.provider)
            return None

    async def confirm(self, chat: Chat, code: str) -> bool:
        """Проверяет исходный канал, исключая подмену почты и слияние пользователей."""
        async with self.db.begin():
            await lock_mail_quota(self.db)
            grant = await self._take(code, ("link", "email"))
            if not grant or not grant.user_id:
                return False
            user = await self.db.get(User, grant.user_id, with_for_update=True)
            if not user or not user.active:
                return False
            if grant.purpose == "link":
                source = await self.db.get(Channel, (grant.provider, grant.subject))
                if not source or source.user_id != user.id:
                    return False
                return await self._attach(chat, user.id)
            if (grant.provider, grant.subject) != (chat.provider, chat.subject):
                return False
            if user.email_confirmed:
                return user.email == grant.address and await self._attach(chat, user.id)
            if not grant.address or await self._owner(chat) != user:
                return False
            if await self.db.scalar(select(User.id).where(User.email == grant.address)):
                return False
            user.email = grant.address
            user.email_confirmed = True
            self.db.add(AuthEvent(user_id=user.id, action="link", method="email"))
            return True

    async def merge(self, chat: Chat, token: str) -> bool:
        """Переносит единственный чат дубля без ролей в подтверждённый почтовый аккаунт."""
        async with self.db.begin():
            grant = await self._take(token, ("merge",))
            if not grant or (grant.provider, grant.subject) != (chat.provider, chat.subject):
                return False
            source = await self._owner(chat)
            if (
                not source
                or not source.active
                or source.email_confirmed
                or source.password_hash != "!"
                or not grant.user_id
            ):
                return False
            target = await self.db.get(User, grant.user_id, with_for_update=True)
            if (
                not target
                or not target.active
                or not target.email_confirmed
                or target.email != grant.address
            ):
                return False
            if await self.db.scalar(select(UserRole.user_id).where(UserRole.user_id == source.id)):
                return False
            conflict = await self.db.scalar(
                select(Channel.user_id).where(
                    ((Channel.user_id == source.id) & (Channel.provider != chat.provider))
                    | ((Channel.user_id == target.id) & (Channel.provider == chat.provider)),
                )
            )
            if conflict:
                return False
            await self.db.execute(
                update(Channel).where(Channel.user_id == source.id).values(user_id=target.id)
            )
            await self.db.execute(
                update(QuoteOwner).where(QuoteOwner.user_id == source.id).values(user_id=target.id)
            )
            await self.db.execute(
                text("""
                INSERT INTO quote_daily_usage(user_id, local_date, used)
                SELECT :target, local_date, used FROM quote_daily_usage WHERE user_id = :source
                ON CONFLICT (user_id, local_date)
                DO UPDATE SET used = quote_daily_usage.used + excluded.used
            """),
                {"source": source.id, "target": target.id},
            )
            for model in (QuoteDailyUsage, Session, Code):
                await self.db.execute(delete(model).where(model.user_id == source.id))
            await self.db.execute(
                update(AuthEvent).where(AuthEvent.user_id == source.id).values(user_id=target.id),
            )
            self.db.add(AuthEvent(user_id=target.id, action="merge", method=chat.provider))
            source.active = False
            return True
