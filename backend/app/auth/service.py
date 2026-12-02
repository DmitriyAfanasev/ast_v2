"""Password hashing and persistent server-side sessions."""

import asyncio
import hashlib
import hmac
import secrets
from datetime import timedelta
from uuid import uuid4

SESSION_SECONDS = 12 * 60 * 60
COOKIE_NAME = "ast_session"


def normalize_email(email: str) -> str:
    return email.strip().lower()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${salt.hex()}${derived.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, n, r, p, salt, expected = stored.split("$")
        if (algorithm, n, r, p) != ("scrypt", "16384", "8", "1"):
            return False
        result = hashlib.scrypt(
            password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1, dklen=32
        )
        return hmac.compare_digest(result, bytes.fromhex(expected))
    except (ValueError, TypeError):
        return False


def session_hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# A missing account still incurs the same password-hashing cost.
DUMMY_HASH = hash_password(secrets.token_urlsafe(24))


class AuthStore:
    def __init__(self, pool):
        self.pool = pool

    async def create_user(self, email: str, password: str):
        password_hash = await asyncio.to_thread(hash_password, password)
        async with self.pool.acquire() as c:
            return await c.fetchrow(
                "INSERT INTO auth_users(id,email,password_hash) VALUES($1,$2,$3) RETURNING id,email",
                uuid4(),
                normalize_email(email),
                password_hash,
            )

    async def authenticate(self, email: str, password: str):
        email = normalize_email(email)
        async with self.pool.acquire() as c, c.transaction():
            # Serialize attempts for each account across API processes.
            await c.execute("SELECT pg_advisory_xact_lock(hashtext($1))", "auth:" + email)
            await c.execute(
                "DELETE FROM auth_login_attempts WHERE updated_at < now() - interval '1 day'"
            )
            attempts = await c.fetchrow("SELECT * FROM auth_login_attempts WHERE email=$1", email)
            if (
                attempts
                and attempts["locked_until"]
                and await c.fetchval("SELECT $1::timestamptz > now()", attempts["locked_until"])
            ):
                return None
            user = await c.fetchrow(
                "SELECT id,email,password_hash,active FROM auth_users WHERE email=$1", email
            )
            valid = await asyncio.to_thread(
                verify_password, password, user["password_hash"] if user else DUMMY_HASH
            )
            if not user or not user["active"] or not valid:
                await c.execute(
                    """INSERT INTO auth_login_attempts(email,failures,updated_at) VALUES($1,1,now())
                    ON CONFLICT(email) DO UPDATE SET
                    failures=CASE WHEN auth_login_attempts.updated_at < now() - interval '15 minutes' THEN 1 ELSE auth_login_attempts.failures+1 END,
                    locked_until=CASE WHEN auth_login_attempts.updated_at >= now() - interval '15 minutes' AND auth_login_attempts.failures+1 >= 5 THEN now()+interval '15 minutes' ELSE NULL END,
                    updated_at=now()""",
                    email,
                )
                return None
            await c.execute("DELETE FROM auth_login_attempts WHERE email=$1", email)
            return {"id": user["id"], "email": user["email"]}

    async def create_session(self, user_id, old_session: str | None = None):
        session = secrets.token_urlsafe(32)
        async with self.pool.acquire() as c, c.transaction():
            await c.execute("DELETE FROM auth_sessions WHERE expires_at <= now()")
            if old_session:
                await c.execute(
                    "DELETE FROM auth_sessions WHERE session_hash=$1", session_hash(old_session)
                )
            await c.execute(
                "INSERT INTO auth_sessions(session_hash,user_id,expires_at) VALUES($1,$2,now()+$3::interval)",
                session_hash(session),
                user_id,
                timedelta(seconds=SESSION_SECONDS),
            )
        return session

    async def get_user(self, session: str):
        if len(session) > 256:
            return None
        async with self.pool.acquire() as c:
            row = await c.fetchrow(
                """SELECT u.id,u.email FROM auth_sessions s JOIN auth_users u ON u.id=s.user_id
                WHERE s.session_hash=$1 AND s.expires_at > now() AND u.active""",
                session_hash(session),
            )
            return dict(row) if row else None

    async def delete_session(self, session: str):
        async with self.pool.acquire() as c:
            await c.execute(
                "DELETE FROM auth_sessions WHERE session_hash=$1", session_hash(session)
            )
