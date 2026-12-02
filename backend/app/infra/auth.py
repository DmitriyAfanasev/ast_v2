"""PostgreSQL storage for accounts, sessions and roles."""

import asyncio
import secrets
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import (
    DUMMY_HASH,
    SESSION_SECONDS,
    hash_password,
    normalize_email,
    session_hash,
    verify_password,
)
from app.infra.models import LoginAttempt, Permission, Role, RolePermission, Session, User, UserRole


class AuthStore:
    def __init__(self, pool, engine):
        self.pool = pool
        self.engine = engine

    async def create_user(self, email: str, password: str):
        password_hash = await asyncio.to_thread(hash_password, password)
        async with AsyncSession(self.engine) as connection, connection.begin():
            user_id = uuid4()
            await connection.execute(
                insert(User).values(
                    id=user_id, email=normalize_email(email), password_hash=password_hash
                )
            )
            await connection.execute(insert(UserRole).values(user_id=user_id, role_name="user"))
            return {"id": user_id, "email": normalize_email(email)}

    async def authenticate(self, email: str, password: str):
        email = normalize_email(email)
        async with AsyncSession(self.engine) as db, db.begin():
            await db.execute(select(func.pg_advisory_xact_lock(func.hashtext("auth:" + email))))
            now = await db.scalar(select(func.now()))
            await db.execute(
                delete(LoginAttempt).where(LoginAttempt.updated_at < now - timedelta(days=1))
            )
            attempts = await db.get(LoginAttempt, email)
            if attempts and attempts.locked_until and attempts.locked_until > now:
                return None
            user = await db.scalar(select(User).where(User.email == email))
            valid = await asyncio.to_thread(
                verify_password, password, user.password_hash if user else DUMMY_HASH
            )
            if not user or not user.active or not valid:
                if attempts is None:
                    attempts = LoginAttempt(email=email, failures=1, updated_at=now)
                    db.add(attempts)
                else:
                    recent = attempts.updated_at >= now - timedelta(minutes=15)
                    attempts.failures = attempts.failures + 1 if recent else 1
                    attempts.locked_until = (
                        now + timedelta(minutes=15) if recent and attempts.failures >= 5 else None
                    )
                    attempts.updated_at = now
                return None
            if attempts:
                await db.delete(attempts)
            return {"id": user.id, "email": user.email}

    async def create_session(self, user_id, old_session: str | None = None):
        session = secrets.token_urlsafe(32)
        async with AsyncSession(self.engine) as db, db.begin():
            now = await db.scalar(select(func.now()))
            await db.execute(delete(Session).where(Session.expires_at <= now))
            if old_session:
                await db.execute(
                    delete(Session).where(Session.session_hash == session_hash(old_session))
                )
            db.add(
                Session(
                    session_hash=session_hash(session),
                    user_id=user_id,
                    expires_at=now + timedelta(seconds=SESSION_SECONDS),
                )
            )
        return session

    async def get_user(self, session: str):
        if len(session) > 256:
            return None
        async with AsyncSession(self.engine) as connection:
            row = (
                (
                    await connection.execute(
                        select(User.id, User.email)
                        .join(Session, Session.user_id == User.id)
                        .where(
                            Session.session_hash == session_hash(session),
                            Session.expires_at > func.now(),
                            User.active.is_(True),
                        )
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            roles = (
                await connection.scalars(
                    select(UserRole.role_name)
                    .where(UserRole.user_id == row["id"])
                    .order_by(UserRole.role_name)
                )
            ).all()
            permissions = (
                await connection.scalars(
                    select(Permission.name)
                    .join(RolePermission, RolePermission.permission_name == Permission.name)
                    .join(UserRole, UserRole.role_name == RolePermission.role_name)
                    .where(UserRole.user_id == row["id"])
                    .distinct()
                    .order_by(Permission.name)
                )
            ).all()
            return {**row, "roles": list(roles), "permissions": list(permissions)}

    async def set_role(self, email: str, role: str, grant: bool):
        async with AsyncSession(self.engine) as connection, connection.begin():
            user_id = await connection.scalar(
                select(User.id).where(User.email == normalize_email(email))
            )
            exists = await connection.scalar(select(Role.name).where(Role.name == role))
            if user_id is None or exists is None:
                raise ValueError("Пользователь или роль не найдены")
            if grant:
                await connection.execute(
                    insert(UserRole)
                    .values(user_id=user_id, role_name=role)
                    .on_conflict_do_nothing()
                )
            else:
                await connection.execute(
                    delete(UserRole).where(UserRole.user_id == user_id, UserRole.role_name == role)
                )

    async def delete_session(self, session: str):
        async with AsyncSession(self.engine) as db, db.begin():
            await db.execute(delete(Session).where(Session.session_hash == session_hash(session)))
