"""Выдача токенов HTTP-сессий в транзакции PostgreSQL."""

import secrets
from datetime import timedelta
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts.channels import Method
from app.core.security import SESSION_SECONDS, session_hash
from app.infra.models import Session
from app.infra.models.access import AuthEvent


async def issue_session(
    db: AsyncSession,
    user_id: UUID,
    old_session: str | None,
    method: Method = "email",
) -> str:
    """Записывает сессию и аннулирует старую в транзакции вызывающей стороны.

    :param db: Сессия базы данных для текущей операции.
    :param user_id: Идентификатор пользователя.
    :param method: Подтверждённый способ входа для истории владельца.
    :param old_session: Прежняя сессия пользователя.
    :returns: Идентификатор созданной сессии.
    """
    db.add(AuthEvent(user_id=user_id, action="login", method=method))
    token = secrets.token_urlsafe(32)
    now = (await db.execute(select(func.now()))).scalar_one()
    await db.execute(delete(Session).where(Session.expires_at <= now))
    if old_session:
        await db.execute(delete(Session).where(Session.session_hash == session_hash(old_session)))
    db.add(
        Session(
            session_hash=session_hash(token),
            user_id=user_id,
            expires_at=now + timedelta(seconds=SESSION_SECONDS),
        ),
    )
    return token
