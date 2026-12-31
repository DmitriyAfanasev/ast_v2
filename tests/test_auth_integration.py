"""Интеграционные проверки авторизации на выделенной базе PostgreSQL."""

import asyncio
import os
from threading import Event
from uuid import UUID, uuid4

import asyncpg
import pytest
from app.accounts.errors import AccountAlreadyExists, VerificationSendLimit
from app.accounts.models import AccountProfile
from app.core.security import session_hash
from app.domain.quote_contacts import QuoteContacts
from app.infra.auth import AuthStore, prune_login_attempts
from app.infra.channels import ChannelStore
from app.infra.database import create_engine
from app.infra.password_recovery import PostgresPasswordReset
from app.infra.postgres import PostgresQuotes
from app.infra.registration import PostgresRegistration
from app.quotes.models import Quote, Status
from app.quotes.quota import DAILY_QUOTE_LIMIT, QuoteQuotaExceeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker


async def test_password_reset_revokes_sessions_and_expires() -> None:
    """Проверяет срок ссылки, квоту, однократное применение и отзыв всех сессий."""
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    engine = create_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    email = f"{uuid4()}@example.com"
    password = "original-password"
    new_password = "new-strong-password"
    expired, current, pending = (session_hash(uuid4().hex) for _ in range(3))

    async def reset_current() -> bool:
        """Применяет ссылку в независимой транзакции для проверки конкурентных запросов."""
        async with sessions() as session:
            return await PostgresPasswordReset(session).reset_password(current, new_password)

    try:
        async with sessions() as session:
            auth = AuthStore(session)
            reset = PostgresPasswordReset(session)
            registration = PostgresRegistration(session)
            user = await auth.create_user(email, password)
            old_sessions = [await auth.sign_in(email, password, None) for _ in range(2)]
            assert all(old_sessions)
            pending_email = f"{uuid4()}@example.com"
            assert await registration.issue_link(
                pending_email, pending, create=True, daily_limit=200
            )
            assert not await reset.issue_link(pending_email, current, 200)
            assert not await reset.reset_password(pending, new_password)
            async with session.begin():
                used: int = (
                    await session.execute(
                        text(
                            "SELECT COUNT(*) FROM auth_verification_sends "
                            "WHERE issued_at > clock_timestamp() - interval '24 hours'",
                        )
                    )
                ).scalar_one()
            assert await reset.issue_link(email, expired, used + 1)
            assert not await reset.issue_link(email, current, used + 1)
            async with session.begin():
                await session.execute(
                    text(
                        "UPDATE auth_users SET reset_issued_at = now() - interval '31 minutes' "
                        "WHERE id = :id",
                    ),
                    {"id": user["id"]},
                )
            assert not await reset.reset_password(expired, new_password)
            with pytest.raises(VerificationSendLimit):
                await reset.issue_link(email, current, used + 1)
            assert await reset.issue_link(email, current, used + 2)
            assert sorted(await asyncio.gather(reset_current(), reset_current())) == [False, True]
            for old in old_sessions:
                assert old is not None
                assert await auth.get_user(old.token) is None
            assert await auth.sign_in(email, password, None) is None
            signed_in = await auth.sign_in(email, new_password, None)
            assert signed_in is not None and signed_in.user == user
    finally:
        await engine.dispose()


async def test_pending_registration_expires_and_confirms_once() -> None:
    """Проверяет квоту, срок ссылки и однократное подтверждение с ротацией сессии."""
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    engine = create_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    email = f"{uuid4()}@example.com"
    password = "strong-password-123"
    old_token, new_token = (session_hash(uuid4().hex) for _ in range(2))

    async def confirm(old_session: str) -> str | None:
        """Пытается погасить ссылку через отдельное подключение."""
        async with sessions() as session:
            return await PostgresRegistration(session).confirm_email(
                new_token, password, old_session
            )

    try:
        async with sessions() as session:
            registration = PostgresRegistration(session)
            auth = AuthStore(session)
            async with session.begin():
                used: int = (
                    await session.execute(
                        text(
                            "SELECT COUNT(*) FROM auth_verification_sends "
                            "WHERE issued_at > clock_timestamp() - interval '24 hours'",
                        )
                    )
                ).scalar_one()
            user = await registration.issue_link(
                email, old_token, create=True, daily_limit=used + 1
            )
            assert user is not None
            assert await auth.sign_in(email, password, None) is None
            assert (
                await registration.issue_link(email, new_token, create=False, daily_limit=used + 1)
                is None
            )
            async with session.begin():
                await session.execute(
                    text(
                        "UPDATE auth_users SET verification_issued_at = now() - interval '25 hours' "
                        "WHERE id = :id",
                    ),
                    {"id": user["id"]},
                )
            assert await registration.confirm_email(old_token, password, None) is None
            with pytest.raises(VerificationSendLimit):
                await registration.issue_link(email, new_token, create=False, daily_limit=used + 1)
            assert (
                await registration.issue_link(email, new_token, create=False, daily_limit=used + 2)
                == user
            )
            assert await registration.confirm_email(old_token, password, None) is None
            previous_user = await auth.create_user(f"{uuid4()}@example.com", password)
            previous_login = await auth.sign_in(previous_user["email"], password, None)
            assert previous_login is not None
            old_session = previous_login.token
            attempts = await asyncio.gather(confirm(old_session), confirm(old_session))
            new_sessions = [token for token in attempts if token is not None]
            assert len(new_sessions) == 1
            assert await auth.get_user(old_session) is None
            signed_in = await auth.get_user(new_sessions[0])
            assert signed_in is not None and signed_in["id"] == user["id"]
            login = await auth.sign_in(email, password, None)
            assert login is not None and login.user == user
            history = await ChannelStore(session).recent(user["id"])
            assert [(e.action, e.method) for e in history] == [
                ("login", "email"),
                ("login", "email"),
                ("register", "email"),
            ]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_auth_storage_and_quote_ownership() -> None:
    """Проверяет хранение сессий, отзыв роли, блокировку входа и владельца заявки."""
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    pool = await asyncpg.create_pool(url)
    engine = create_engine(url)
    session = async_sessionmaker(engine, expire_on_commit=False)()
    try:
        repo = PostgresQuotes(session)
        auth = AuthStore(session)
        email = f"{uuid4()}@example.com"
        user = await auth.create_user(email.upper(), "correct-password")
        assert await auth.get_profile(user["id"]) == AccountProfile()
        contacts = QuoteContacts(
            manager_name="Дмитрий",
            manager_phone="+71234567890",
            manager_email="manager@example.com",
        )
        profile = AccountProfile(first_name="Иван", phone="+79990001122")
        assert await auth.save_profile(user["id"], profile) == profile
        assert await auth.get_profile(user["id"]) == profile
        with pytest.raises(AccountAlreadyExists):
            await auth.create_user(email, "another-password")
        assert await auth.sign_in(email, "wrong", None) is None
        login = await auth.sign_in(email.upper(), "correct-password", None)
        assert login is not None and login.user == user
        token = login.token
        assert (await auth.get_user(token))["id"] == user["id"]
        assert (await auth.get_user(token))["permissions"] == []
        await auth.set_role(email, "admin", True)
        assert "mail.history.read" in (await auth.get_user(token))["permissions"]
        await auth.set_role(email, "admin", False)
        assert (await auth.get_user(token))["permissions"] == []
        async with pool.acquire() as c:
            assert await c.fetchval(
                "SELECT session_hash FROM auth_sessions WHERE user_id=$1",
                user["id"],
            ) == session_hash(token)
        quote = await repo.create("https://example.com", "drom", user["id"], contacts=contacts)
        assert quote.request_source == "browser"
        other_quote = await repo.create("https://example.com/2", "drom", user["id"])
        assert (await repo.get(other_quote.id)).contacts is None
        updated_profile = AccountProfile(first_name="Иван")
        assert await auth.save_profile(user["id"], updated_profile) == updated_profile
        assert (await repo.get(quote.id)).contacts == contacts
        assert await repo.begin(quote.id, 1)
        await repo.fail(quote.id, 1, "Ошибка", retry=False)
        assert (await repo.retry(quote.id)).contacts == contacts
        assert await repo.owned_by(quote.id, user["id"])
        assert not await repo.owned_by(quote.id, uuid4())
        new_login = await auth.sign_in(email, "correct-password", token)
        assert new_login is not None
        rotated = new_login.token
        assert await auth.get_user(token) is None
        assert await auth.get_user(rotated)
        await auth.delete_session(rotated)
        assert await auth.get_user(rotated) is None
        for _ in range(5):
            assert await auth.sign_in(email, "wrong", None) is None
        assert await auth.sign_in(email, "correct-password", None) is None
    finally:
        await session.close()
        await engine.dispose()
        await pool.close()


async def test_quote_quota_is_atomic_and_resets_each_day() -> None:
    """Проверяет конкурентные запросы, ручной повтор и смену календарного дня."""
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    engine = create_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def create(user_id: UUID) -> Quote | None:
        """Создаёт заявку через независимое подключение или получает отказ по квоте."""
        async with sessions() as session:
            try:
                return await PostgresQuotes(session).create(
                    "https://auto.drom.ru/toyota/camry/12345678.html",
                    "drom",
                    user_id,
                    enforce_daily_limit=True,
                )
            except QuoteQuotaExceeded:
                return None

    try:
        async with sessions() as session:
            auth = AuthStore(session)
            user = await auth.create_user(f"{uuid4()}@example.com", "correct-password")
            other = await auth.create_user(f"{uuid4()}@example.com", "correct-password")
            user_id = user["id"]
            repo = PostgresQuotes(session)
            assert await repo.get_daily_usage(user_id) == 0
            submissions = await asyncio.gather(
                *(create(user_id) for _ in range(DAILY_QUOTE_LIMIT + 2)),
            )
            accepted = [item for item in submissions if item is not None]
            assert len(accepted) == DAILY_QUOTE_LIMIT
            assert await create(other["id"]) is not None
            assert await repo.get_daily_usage(user_id) == DAILY_QUOTE_LIMIT
            assert await repo.get_daily_usage(other["id"]) == 1
            quote_id = accepted[0].id
            assert await repo.begin(quote_id, 1)
            await repo.fail(quote_id, 1, "Ошибка", retry=False)
            with pytest.raises(QuoteQuotaExceeded):
                await repo.retry(quote_id, quota_user_id=user_id)
            failed = await repo.get(quote_id)
            assert failed and (failed.status, failed.attempt) == (Status.FAILED, 1)

            async with session.begin():
                await session.execute(
                    text(
                        "UPDATE quote_daily_usage SET local_date = local_date - 1 WHERE user_id = :id"
                    ),
                    {"id": user_id},
                )
            assert await repo.get_daily_usage(user_id) == 0
            retried = await repo.retry(quote_id, quota_user_id=user_id)
            assert retried and (retried.status, retried.attempt) == (Status.QUEUED, 2)
            assert await repo.retry(quote_id, quota_user_id=user_id) is None
            assert await repo.get_daily_usage(user_id) == 1
            submissions = await asyncio.gather(
                *(create(user_id) for _ in range(DAILY_QUOTE_LIMIT)),
            )
            assert sum(item is not None for item in submissions) == DAILY_QUOTE_LIMIT - 1
    finally:
        await engine.dispose()


async def test_attempt_cleanup_during_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """Уборка во время проверки пароля не теряет первую ошибку после долгого перерыва."""
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    engine = create_engine(url)
    email = f"{uuid4()}@example.com"
    loop = asyncio.get_running_loop()
    checking = asyncio.Event()
    release = Event()

    def verify(password: str, stored: str) -> bool:
        """Задерживает проверку до завершения конкурентной уборки."""
        loop.call_soon_threadsafe(checking.set)
        if not release.wait(5):
            raise TimeoutError("Уборка не завершилась во время проверки пароля")
        return False

    monkeypatch.setattr("app.infra.auth.verify_password", verify)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO auth_login_attempts(email, failures, updated_at) "
                    "VALUES (:email, 4, now() - interval '2 days')"
                ),
                {"email": email},
            )
        async with async_sessionmaker(engine)() as session, asyncio.TaskGroup() as work:
            attempt = work.create_task(AuthStore(session).sign_in(email, "wrong", None))
            try:
                async with asyncio.timeout(4):
                    await checking.wait()
                    await prune_login_attempts(engine)
            finally:
                release.set()
        assert attempt.result() is None
        async with engine.connect() as connection:
            assert await connection.scalar(
                text("SELECT failures FROM auth_login_attempts WHERE email = :email"),
                {"email": email},
            ) == 1
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                text("DELETE FROM auth_login_attempts WHERE email = :email"),
                {"email": email},
            )
        await engine.dispose()
