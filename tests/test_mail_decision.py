"""Проверки ручного выбора типа письма в истории обращений."""

import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from app.accounts.models import SessionUser
from app.accounts.ports import SessionAccounts
from app.api.main import app
from app.core.config import Settings
from app.core.security import COOKIE_NAME
from app.domain.errors import EntityNotFound, StateConflict
from app.domain.permissions import MAIL_HISTORY_READ
from app.infra.models import MailCursor, MailMessage, MailPendingReadFlag
from app.mail import worker
from app.mail.history import history
from app.mail.models import MailDecision, MailRetryResult
from app.mail.ports import MailDecisions, MailListingChoices
from app.mail.store import MailStore
from app.services.mailbox import ImapReadError, IncomingMail, Mailbox, MailSettings
from fastapi import status
from playwright.async_api import Route, async_playwright, expect
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

DB = os.getenv("TEST_MAIL_DATABASE_URL")
URL = "/api/mail/requests/classify"
CHOICE_URL = "/api/mail/requests/select-listing"
PREVIEW_URL = "/api/mail/requests/preview-listings"
CONFIRM_URL = "/api/mail/requests/confirm-preview"
SECOND = "https://auto.drom.ru/toyota/camry/12345678.html"
LISTING = "https://auto.ru/cars/used/sale/zeekr/x/123456789-abcdef/"


async def test_decision_api(dishka_overrides: Callable[[dict[type, object]], None]) -> None:
    """Разрешает два варианта выбора только с правом на историю и со своего сайта."""
    user: SessionUser = {
        "id": uuid4(),
        "email": "operator@example.org",
        "roles": [],
        "permissions": [],
    }
    decisions = Mock(spec=MailDecisions)
    accounts = Mock(get_user=AsyncMock(return_value=user))
    choices = Mock(spec=MailListingChoices)
    dishka_overrides({
        SessionAccounts: accounts, MailDecisions: decisions, MailListingChoices: choices,
    })
    body = {"message_id": "id", "category": "request"}
    choice = {"message_id": "id", "listing_url": LISTING}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        assert (await client.post(URL, json=body)).status_code == status.HTTP_401_UNAUTHORIZED
        client.cookies.set(COOKIE_NAME, "operator")
        assert (await client.post(URL, json=body)).status_code == status.HTTP_403_FORBIDDEN
        denied = await client.post(CHOICE_URL, json=choice)
        assert denied.status_code == status.HTTP_403_FORBIDDEN
        user["permissions"].append(MAIL_HISTORY_READ)
        denied = await client.post(
            CHOICE_URL, json=choice, headers={"origin": "https://other.example"},
        )
        assert denied.status_code == status.HTTP_403_FORBIDDEN
        choices.select_listing.assert_not_awaited()
        for path, payload in (
            (PREVIEW_URL, {"message_id": "id", "picks": [{"position": 0, "url": LISTING}]}),
            (CONFIRM_URL, {"message_id": "id", "preview_id": str(uuid4())}),
        ):
            denied = await client.post(
                path, json=payload, headers={"origin": "https://other.example"},
            )
            assert denied.status_code == status.HTTP_403_FORBIDDEN
            assert (await client.post(path, json=payload)).status_code == status.HTTP_202_ACCEPTED
        accepted = await client.post(CHOICE_URL, json=choice)
        assert accepted.status_code == status.HTTP_202_ACCEPTED
        choices.select_listing.side_effect = StateConflict("Выбор уже сделан")
        repeated = await client.post(CHOICE_URL, json=choice)
        assert repeated.status_code == status.HTTP_409_CONFLICT
        cross = await client.post(URL, json=body, headers={"origin": "https://other.example"})
        assert cross.status_code == status.HTTP_403_FORBIDDEN
        invalid = await client.post(URL, json={**body, "category": "uncertain"})
        assert invalid.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        decisions.decide.assert_not_awaited()
        assert (await client.post(URL, json=body)).json() == {"status": "pending_processing"}
        body["category"] = "other"
        assert (await client.post(URL, json=body)).json() == {"status": "ignored_other"}
        decisions.decide.side_effect = StateConflict("Выбор уже сделан")
        assert (await client.post(URL, json=body)).status_code == status.HTTP_409_CONFLICT
        decisions.decide.side_effect = EntityNotFound("Нет письма")
        assert (await client.post(URL, json=body)).status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.skipif(not DB, reason="Нужен отдельный PostgreSQL с миграциями")
async def test_non_request_remains_unread_even_with_old_pending_flags() -> None:
    """Не отмечает не-заявки и старые отложенные флаги, сохраняя прочтение отправленной КП."""
    assert DB is not None
    engine = create_async_engine(DB.replace("postgresql://", "postgresql+asyncpg://", 1))
    address = f"read-flags-{uuid4()}@example.org"
    mailbox = Mock(spec=Mailbox)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            store = MailStore(session, address)
            await store.ensure_cursor()
            await store.initialize_cursor(7, 0)
            messages = [
                IncomingMail(uid, "client@example.org", "Тема", str(uid), "Текст")
                for uid in (1, 2, 3)
            ]
            await store.ingest(7, messages)
            automatic = await store.claim_message(7)
            assert automatic
            await store.set_category(automatic, "other")
            await store.finish_message(automatic, "ignored_other")
            manual = await store.claim_message(7)
            assert manual
            await store.set_category(manual, "uncertain")
            await store.finish_message(manual, "classification_uncertain")
            await store.decide(manual.message.message_id, MailDecision.OTHER)
            assert not await store.pending_flags(7)
            async with session.begin():
                await session.execute(
                    update(MailMessage)
                    .where(MailMessage.mailbox == address, MailMessage.uid == 3)
                    .values(status="sent", category="request"),
                )
                session.add_all([
                    MailPendingReadFlag(mailbox=address, validity=7, uid=uid)
                    for uid in (1, 2, 3)
                ])
            await worker._mark_pending(store, mailbox, 7)
            mailbox.mark_read.assert_called_once_with(3, 7)
            assert not await store.pending_flags(7)
    finally:
        async with engine.begin() as conn:
            for model in (MailPendingReadFlag, MailMessage, MailCursor):
                await conn.execute(delete(model).where(model.mailbox == address))
        await engine.dispose()


@pytest.mark.skipif(not DB, reason="Нужен отдельный PostgreSQL с миграциями")
@pytest.mark.usefixtures("single_mail_request")
async def test_decision_queue_and_ignore(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверяет гонку решений, поиск без классификации и пересмотр ручного отказа."""
    assert DB is not None
    engine = create_async_engine(DB.replace("postgresql://", "postgresql+asyncpg://", 1))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    address = f"manual-{uuid4()}@example.org"
    messages = [
        IncomingMail(uid, "test@example.org", "Fwd: FW: Поиск", str(uid), "> Найдите Zeekr X")
        for uid in (1, 2, 3)
    ]
    classifier = AsyncMock()
    classifier.complete.side_effect = [
        '{"kind":"uncertain"}',
        '{"kind":"uncertain"}',
        '{"kind":"other"}',
    ]
    processing = worker.MailProcessing(
        Settings.model_construct(),
        worker.OfferPricing(),
        classifier,
    )
    search = AsyncMock(return_value=None)
    monkeypatch.setattr("app.mail.scenarios.search.prepare_offer", search)
    mailbox = Mock(spec=Mailbox)
    try:
        async with sessions() as session, sessions() as another:
            store = MailStore(session, address)
            await store.ensure_cursor()
            await store.initialize_cursor(7, 0)
            await store.ingest(7, messages)
            with pytest.raises(StateConflict):
                await store.decide("1", MailDecision.OTHER)
            for _ in messages:
                claim = await store.claim_message(7)
                assert claim is not None
                await worker.process_message(store, mailbox, claim, processing)
            classifier.complete.reset_mock()
            search.assert_not_awaited()
            results = await asyncio.gather(
                store.decide("1", MailDecision.REQUEST),
                MailStore(another, address).decide("1", MailDecision.REQUEST),
                return_exceptions=True,
            )
            assert results.count(None) == 1
            assert any(isinstance(result, StateConflict) for result in results)
            with pytest.raises(StateConflict):
                await store.decide("1", MailDecision.OTHER)
            await store.decide("2", MailDecision.OTHER)
            with pytest.raises(StateConflict):
                await store.decide("2", MailDecision.OTHER)
            async with session.begin():
                page = await history(session, address, None, "UTC", 20, None)
                assert (page["total"], page["requests"], page["needs_attention"]) == (1, 1, 0)
                assert page["items"][0]["status"] == "pending_processing"
                assert page["items"][0]["processing_error"] is None
                other = await history(
                    session, address, None, "UTC", 20, None, status_filter="ignored_other",
                )
                assert other["total"] == 2 and other["requests"] == 0
                assert {item["uid"]: item["request_text"] for item in other["items"]} == {
                    2: messages[1].text,
                    3: messages[2].text,
                }
            assert not await store.pending_flags(7)
            first = await store.claim_message(7)
            assert first is not None and first.message.uid == 1
            await store.recover_processing(7)
            recovered = await store.claim_message(7)
            assert recovered is not None
            await worker.process_message(store, mailbox, recovered, processing)
            assert await store.retry_failed_request("1") == MailRetryResult.QUEUED
            retry = await store.claim_message(7)
            assert retry is not None
            await worker.process_message(store, mailbox, retry, processing)
            classifier.complete.assert_not_awaited()
            assert search.await_count == 2
            assert await store.claim_message(7) is None
            assert not await store.due_outgoing()
            await store.decide("2", MailDecision.REQUEST)
            corrected = await store.claim_message(7)
            assert corrected and corrected.confirmed_request and corrected.message.uid == 2
            await store.decide("3", MailDecision.REQUEST)
            missed = await store.claim_message(7)
            assert missed and missed.message.uid == 3
            await worker.process_message(store, mailbox, missed, processing)
            classifier.complete.assert_not_awaited()
            assert search.await_count == 3
    finally:
        async with engine.begin() as conn:
            for model in (MailPendingReadFlag, MailMessage, MailCursor):
                await conn.execute(delete(model).where(model.mailbox == address))
        await engine.dispose()


@pytest.mark.skipif(not DB, reason="Нужен выделенный PostgreSQL с применёнными миграциями")
async def test_retry_after_classification_failure() -> None:
    """Повтор не подтверждает категорию, не дублирует задание и не затрагивает готовый ответ."""
    assert DB is not None
    engine = create_async_engine(DB.replace("postgresql://", "postgresql+asyncpg://", 1))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    address = f"retry-{uuid4()}@example.org"
    try:
        async with sessions() as session, sessions() as another:
            store = MailStore(session, address)
            await store.ensure_cursor()
            await store.initialize_cursor(7, 0)
            await store.ingest(
                7,
                [IncomingMail(1, "test@example.org", "Поиск", "id", "Ищу GLE 450d")],
            )
            claim = await store.claim_message(7)
            assert claim is not None
            await store.finish_message(
                claim, "failed_or_delivery_unknown", processing_error="Ошибка классификации",
            )
            results = await asyncio.gather(
                store.retry_failed_request("id"),
                MailStore(another, address).retry_failed_request("id"),
            )
            assert set(results) == {MailRetryResult.QUEUED, MailRetryResult.NOT_RETRYABLE}
            retry = await store.claim_message(7)
            assert retry is not None and not retry.confirmed_request
            assert retry.message.text == "Ищу GLE 450d"
            await store.finish_message(
                retry, "failed_or_delivery_unknown", processing_error="Ошибка классификации",
            )
            async with session.begin():
                row = await session.get(MailMessage, (address, "id"))
                assert row is not None
                row.response_text = "Сохранённый ответ"
            assert await store.retry_failed_request("id") == MailRetryResult.NOT_RETRYABLE
            assert await store.claim_message(7) is None
    finally:
        async with engine.begin() as conn:
            for model in (MailMessage, MailCursor):
                await conn.execute(delete(model).where(model.mailbox == address))
        await engine.dispose()


@pytest.mark.skipif(not DB, reason="Нужен отдельный PostgreSQL с миграциями")
async def test_recover_and_queue_missed_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """Восстанавливает заявку из IMAP без подмены UID и запускает поиск только по решению."""
    assert DB is not None
    engine = create_async_engine(DB.replace("postgresql://", "postgresql+asyncpg://", 1))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    address = f"missed-{uuid4()}@example.org"
    client = MagicMock()
    client.select.return_value = ("OK", [])
    client.response.return_value = ("UIDVALIDITY", [b"6"])
    connection = MagicMock()
    connection.__enter__.return_value = client
    monkeypatch.setattr("app.services.mailbox.imaplib.IMAP4_SSL", lambda *a, **k: connection)
    mailbox = Mailbox(MailSettings(address, "test"))
    body = "Спрос\r\nVolkswagen Teramont Pro 2026 новый стоимость до 7200тр с ндс"
    parts = []
    for uid, sender, subject in [
        (1, "buyer@example.org", "Fwd: Предлагаем стать поставщиком"),
        (2, "no-reply@example.org", "Код входа"),
        (3, "other@example.org", "Другое письмо"),
    ]:
        raw = (
            f"From: {sender}\r\nMessage-ID: <{uid}@example.org>\r\nSubject: {subject}\r\n"
            "References: <original@example.org>\r\nCc: copy@example.org\r\n"
            f"Content-Type: text/plain; charset=utf-8\r\n\r\n{body}"
        ).encode()
        parts.append((f"1 (UID {uid} BODY[]".encode(), raw))
    client.uid.side_effect = [
        ("OK", [f"1 (UID {uid} RFC822.SIZE 500)".encode() for uid in range(1, 5)]),
        ("OK", parts),
    ]
    try:
        async with sessions() as session, sessions() as another:
            store = MailStore(session, address)
            await store.ensure_cursor()
            await store.initialize_cursor(7, 4)
            async with session.begin():
                for uid in range(1, 5):
                    session.add(
                        MailMessage(
                            mailbox=address, uid=uid, validity=7, status="ignored_other",
                            category="other", message_id=f"<{uid if uid != 3 else 9}@example.org>",
                        ),
                    )
            with pytest.raises(ImapReadError):
                await worker.restore_history(store, mailbox, 7)
            client.response.return_value = ("UIDVALIDITY", [b"7"])
            await worker.restore_history(store, mailbox, 7)
            assert await store.cursor() == (7, 4)
            assert await store.claim_message(7) is None
            assert not await store.pending_flags(7)
            async with session.begin():
                page = await history(session, address, None, "UTC", 20, None, status_filter="all")
                assert (page["total"], page["requests"], page["needs_attention"]) == (1, 0, 0)
                item = page["items"][0]
                assert item["uid"] == 1 and item["status"] == "ignored_other"
                assert item["request_text"] == body
            with pytest.raises(StateConflict):
                await store.decide("<2@example.org>", MailDecision.REQUEST)
            results = await asyncio.gather(
                store.decide(item["message_id"], MailDecision.REQUEST),
                MailStore(another, address).decide(item["message_id"], MailDecision.REQUEST),
                return_exceptions=True,
            )
            assert results.count(None) == 1 and any(isinstance(r, StateConflict) for r in results)
            claim = await store.claim_message(7)
            assert claim and claim.confirmed_request and claim.message.text == body
            assert claim.message.references == "<original@example.org>"
            assert "copy@example.org" in claim.message.participants
            assert await store.claim_message(7) is None
    finally:
        async with engine.begin() as conn:
            for model in (MailMessage, MailCursor):
                await conn.execute(delete(model).where(model.mailbox == address))
        await engine.dispose()


@pytest.mark.parametrize("category", ["request", "other", None, "listing"])
async def test_manual_choice_in_browser(category: str | None) -> None:
    """Проверяет ручной выбор на узком экране с имитацией API и без доступа к почте."""
    dist = Path(__file__).resolve().parents[1] / "frontend" / "dist"
    executable = os.getenv("TEST_PROFILE_CHROMIUM")
    if not executable or not (dist / "index.html").is_file():
        pytest.skip("Нужны TEST_PROFILE_CHROMIUM и сборка frontend")
    decisions: list[dict[str, str]] = []
    item: dict[str, object] = {
        "message_id": "id",
        "subject": "Пересылка",
        "sender": "demo@example.org",
        "request_text": "> Ищу Zeekr X",
        "status": "classification_uncertain" if category else "failed_or_delivery_unknown",
        "category": "uncertain" if category else None,
        "processing_stage": "classifying",
        "processing_error": "Не удалось определить тип обращения.",
    }
    if category == "listing":
        item.update(
            status="no_offer", category="request", processing_stage=None,
            processing_error=(
                "Найдено карточек: 2.\n"
                "• Zeekr X, Дром https://auto.drom.ru/zeekr/x/12345678.html — Другой год.\n"
                f"• Zeekr X, Авто.ру {LISTING}, 5 000 000 ₽ — Другой цвет.\n\n"
                f"Найдено карточек: 1.\n• Toyota, Дром {SECOND}, 5 000 000 ₽ — Год."
            ),
            review_groups=[
                {
                    "name": "Zeekr X", "budget_rub": "5000000",
                    "urls": ["https://auto.drom.ru/zeekr/x/12345678.html", LISTING],
                },
                {"name": "Toyota", "budget_rub": "8000000", "urls": [SECOND]},
            ],
        )

    async def respond(route: Route) -> None:
        """Отдаёт сборку и обновляет тестовую историю по выбору пользователя."""
        url = urlsplit(route.request.url)
        if url.hostname != "ast.test":
            await route.abort()
        elif url.path == "/api/auth/me":
            await route.fulfill(
                json={
                    "id": "test",
                    "email": "operator@example.org",
                    "roles": ["admin"],
                    "permissions": [MAIL_HISTORY_READ],
                },
            )
        elif url.path == PREVIEW_URL and route.request.method == "POST":
            decisions.append(route.request.post_data_json or {})
            item["manual_preview"] = {
                "id": "preview", "picks": decisions[-1]["picks"],
                "prices": [
                    {
                        "vehicle": name, "calculation": {
                            "listing_price_rub": "5000000", "markup_rub": "300000",
                            "total_rub": "5300000", "vat_status": "included",
                            "added_vat_rub": "0", "applied_vat_rate": None,
                        },
                    }
                    for name in ("Zeekr X", "Toyota")
                ],
            }
            await route.fulfill(
                status=status.HTTP_202_ACCEPTED, json={"status": "pending_processing"},
            )
        elif (
            url.path in ("/api/mail/requests/retry", CONFIRM_URL)
            and route.request.method == "POST"
        ):
            decisions.append(route.request.post_data_json or {})
            item.update(
                status="pending_processing", processing_error=None, processing_stage=None,
                manual_preview=None,
            )
            await route.fulfill(status=status.HTTP_202_ACCEPTED, json={"status": "queued"})
        elif url.path == "/api/mail/requests/classify" and route.request.method == "POST":
            decisions.append(route.request.post_data_json or {})
            selected = decisions[-1]["category"]
            item.update(
                category=selected,
                status="pending_processing" if selected == "request" else "ignored_other",
                processing_error=None,
            )
            await route.fulfill(json={"status": item["status"]})
        elif url.path == "/api/mail/requests":
            selected_status = parse_qs(url.query).get("status", [""])[0]
            visible = selected_status in ("all", item["status"]) or (
                not selected_status and item["category"] != "other"
            )
            await route.fulfill(
                json={
                    "items": [item] if visible else [],
                    "total": int(visible),
                    "next_cursor": None,
                    "requests": int(item["category"] == "request"),
                    "sent": 0,
                    "needs_attention": int(not decisions),
                },
            )
        elif url.path.startswith("/assets/"):
            await route.fulfill(path=dist / "assets" / Path(url.path).name)
        elif url.path == "/mail":
            await route.fulfill(path=dist / "index.html")
        else:
            await route.abort()

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=executable)
        try:
            page = await browser.new_page(viewport={"width": 320, "height": 720})
            await page.route("**/*", respond)
            await page.goto("https://ast.test/mail")
            status_filter = page.get_by_label("Статус письма")
            await expect(status_filter.locator("option:checked")).to_have_text("Заявки и проверка")
            await page.get_by_text("Пересылка", exact=True).click()
            await expect(page.get_by_text("> Ищу Zeekr X")).to_be_visible()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            if category == "listing":
                await page.get_by_role("button", name="Выбрать для КП").nth(1).click()
                await page.get_by_role("button", name="Toyota").click()
                await page.get_by_role("button", name="Выбрать для КП").click()
                assert not decisions
                await page.get_by_role("button", name="Подготовить КП (2)").click()
                await expect(page.get_by_text("Выше бюджета на", exact=False)).to_have_count(1)
                assert decisions == [{
                    "message_id": "id",
                    "picks": [{"position": 0, "url": LISTING}, {"position": 1, "url": SECOND}],
                }]
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                button = page.get_by_role("button", name="Отправить КП (2)")
                page.once("dialog", lambda dialog: dialog.dismiss())
                await button.click()
                assert len(decisions) == 1
                page.once("dialog", lambda dialog: dialog.accept())
                async with page.expect_request("**" + CONFIRM_URL) as sent:
                    await button.click()
                assert (await sent.value).post_data_json == {
                    "message_id": "id", "preview_id": "preview",
                }
                await expect(page.get_by_text("Ожидает обработки")).to_be_visible()
                await expect(button).to_have_count(0)
                return
            if category is None:
                await page.get_by_role("button", name="Повторить обработку").click()
                await expect(page.get_by_text("Ожидает обработки")).to_be_visible()
                assert decisions == [{"message_id": "id"}]
                await expect(page.get_by_text("Повторить обработку")).to_have_count(0)
                return
            if category == "other":
                button = page.get_by_role("button", name="Другое")
                page.once("dialog", lambda dialog: dialog.dismiss())
                await button.click()
                assert not decisions
                page.once("dialog", lambda dialog: dialog.accept())
                await button.click()
                await expect(page.get_by_text("За этот период записей нет")).to_be_visible()
                await status_filter.select_option("all")
                await expect(page.locator(".status-badge")).to_have_text("Не заявка")
                await status_filter.select_option("ignored_other")
                await page.get_by_text("Пересылка", exact=True).click()
                await expect(page.get_by_role("button", name="Другое")).to_have_count(0)
                await page.get_by_role("button", name="Это заявка — в очередь").click()
                notice = page.get_by_text("Заявка поставлена в очередь на поиск.")
                await expect(notice).to_be_visible()
                await expect(page.get_by_text("За этот период записей нет")).to_be_visible()
                await status_filter.select_option("all")
                await expect(page.get_by_text("Ожидает обработки")).to_be_visible()
                assert decisions == [
                    {"message_id": "id", "category": "other"},
                    {"message_id": "id", "category": "request"},
                ]
                return
            else:
                await page.get_by_role("button", name="Это заявка — в очередь").click()
                await expect(page.get_by_text("Ожидает обработки")).to_be_visible()
            assert decisions == [{"message_id": "id", "category": category}]
            await expect(page.get_by_role("button", name="Другое")).to_have_count(0)
        finally:
            await browser.close()
