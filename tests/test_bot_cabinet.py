"""Сценарии личного кабинета без запросов к реальным площадкам и ботам."""

import json
import os
from datetime import time
from decimal import Decimal
from pathlib import Path
from secrets import randbits
from uuid import uuid4

import pytest
from app.accounts.bot_views import MAIN, Screen, price
from app.accounts.cabinet import Cabinet
from app.accounts.channels import Chat
from app.api.routers.channels import router
from app.core.config import Settings
from app.infra.auth import AuthStore
from app.infra.bot_delivery import BotDelivery
from app.infra.bot_results import send_document
from app.infra.bot_state import BotState
from app.infra.bot_updates import Update
from app.infra.channels import ChannelStore
from app.infra.container import ApplicationProvider
from app.infra.database import create_engine
from app.infra.files import LocalFiles
from app.infra.postgres import PostgresQuotes
from app.infra.telegram import TelegramBot
from app.mail.telegram import CabinetRelay, TelegramReports
from app.quotes.models import Status, VehicleInfo
from dishka import Provider, Scope, make_async_container, provide
from dishka.integrations.fastapi import setup_dishka
from fastapi import FastAPI, status
from httpx import ASGITransport, AsyncClient, Request
from pydantic import JsonValue, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

URL = "https://auto.ru/cars/used/sale/bmw/x5/1160474816-cdb175de/"


def test_amount_bounds_and_grouping() -> None:
    """Отсекает отрицательные суммы, неверные разделители и потерю копеек."""
    assert price("5 800 000,50") == Decimal("5800000.50")
    assert price("9999999999.99") == Decimal("9999999999.99")
    for value in ("0", "1 2", "NaN", "-1", "1e7", "0.001", "10000000000"):
        assert price(value) is None


def test_private_callbacks() -> None:
    """Принимает кнопки от владельца личного чата и отвергает групповые события."""
    tg = Update.model_validate(
        {
            "update_id": 3,
            "callback_query": {
                "id": "a",
                "from": {"id": 42},
                "message": {"chat": {"id": 42, "type": "private"}},
                "data": "/profile",
            },
        },
    )
    assert tg.parse("telegram") == (Chat("telegram", 42), "cb:a", "/profile")
    assert tg.callback_query and tg.callback_query.message and tg.callback_query.message.chat
    tg.callback_query.message.chat.id = 17
    assert tg.parse("telegram") is None
    mx = Update.model_validate(
        {
            "update_type": "message_callback",
            "callback": {"callback_id": "b", "user": {"user_id": 42}, "payload": "/history"},
            "message": {"recipient": {"chat_type": "dialog"}},
        },
    )
    assert mx.parse("max") == (Chat("max", 42), "cb:b", "/history")
    assert mx.message and mx.message.recipient
    mx.message.recipient.chat_type = "chat"
    assert mx.parse("max") is None


class Capture(BotDelivery):
    """Перехватывает готовые запросы, сохраняя изоляцию от сети."""

    def __init__(self) -> None:
        """Подставляет тестовые параметры доставки."""
        super().__init__(
            Settings.model_validate(
                {
                    "channel_telegram_token": "",
                    "telegram_bot_token": "shared-test",
                    "channel_telegram_secret": "test",
                    "channel_max_token": "test",
                    "channel_max_secret": "test",
                },
            ),
        )
        self.requests: list[Request] = []

    def _post(self, request: Request) -> dict[str, object]:
        """Эмулирует получение одноразового адреса загрузки и токена файла."""
        self.requests.append(request)
        request.read()
        if request.url.path == "/uploads":
            return {"url": "https://upload.example.org/document"}
        return {"token": "doc-token"}


def test_platform_documents() -> None:
    """Проверяет документ с кнопками и отсутствие авторизации MAX на сервере загрузки."""
    sender = Capture()
    screen = Screen("КП", MAIN, b"%PDF-1.7")
    sender.send(Chat("telegram", 42), screen)
    doc = sender.requests[-1]
    assert doc.url.path == "/botshared-test/sendDocument"
    assert b"%PDF-1.7" in doc.content and b"callback_data" in doc.content
    sender.send(Chat("max", 42), screen)
    upload, post = sender.requests[-2:]
    assert b"%PDF-1.7" in upload.content and "authorization" not in upload.headers
    file, keyboard = json.loads(post.content)["attachments"]
    assert file["payload"]["token"] == "doc-token"
    assert keyboard["payload"]["buttons"][0][0]["payload"] == "/new"


class Inbox:
    """Сохраняет письмо для проверки получателя и документа."""

    sent: tuple[str, bytes | None] | None = None

    code: str | None = None

    def ensure_available(self) -> None:
        """Тестовая почта доступна без SMTP."""

    async def send_channel_code(
        self,
        email: str,
        provider: str,
        token: str,
        *,
        merge: bool = False,
    ) -> None:
        """Сохраняет код из письма для завершения диалога."""
        self.code = token

    async def send_offer(self, email: str, screen: Screen) -> None:
        """Фиксирует результат вместо сетевого запроса."""
        self.sent = email, screen.pdf


async def test_cabinet(tmp_path: Path) -> None:
    """Проверяет общий профиль, лимиты, копию с ценой, повтор и изоляцию документов."""
    url = os.getenv("TEST_AUTH_DATABASE_URL")
    if not url:
        pytest.skip("Требуется отдельная тестовая база PostgreSQL")
    engine = create_engine(url)
    try:
        async with engine.connect() as conn, conn.begin() as tx:
            async with AsyncSession(
                conn,
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            ) as db:
                await exercise_cabinet(db, tmp_path)
            await tx.rollback()
    finally:
        await engine.dispose()


async def exercise_cabinet(db: AsyncSession, tmp_path: Path) -> None:
    """Проводит два чата через один кабинет, затем отзывает доступ второго."""
    await check_webhook(db, tmp_path)
    accounts = ChannelStore(db)
    state = BotState(db)
    quotes = PostgresQuotes(db)
    files = LocalFiles(str(tmp_path))
    inbox = Inbox()
    cabinet = Cabinet(accounts, state, AuthStore(db), quotes, files, inbox)
    tg = Chat("telegram", randbits(52))
    mx = Chat("max", tg.subject)
    assert (await cabinet.respond(tg, "/register")).rows == MAIN
    owner = await accounts.member(tg)
    assert owner
    await cabinet.respond(tg, "/edit first_name")
    await cabinet.respond(tg, "123")
    assert "Дмитрий" in (await cabinet.respond(tg, "Дмитрий")).text
    await cabinet.respond(tg, "/manual")
    await cabinet.respond(tg, URL)
    await cabinet.respond(tg, "-5")
    assert await quotes.get_daily_usage(owner.id) == 0
    await cabinet.respond(tg, "5 800 000,50")
    (q,) = await quotes.list_for_user(owner.id, 5)
    assert q.manual_price_rub == Decimal("5800000.50")
    assert await state.claim() is None
    assert await quotes.begin(q.id, 1)
    key = await files.save(q.id, 1, b"%PDF-test")
    await quotes.complete(q.id, 1, key, VehicleInfo("BMW", "X5", 2022))
    item = await state.claim()
    assert item and item.chat == tg and item.quote == q.id
    assert not await state.claim()
    sender = Capture()
    await send_document(item, accounts, quotes, files, sender)
    assert b"%PDF-test" in sender.requests[-1].content
    await state.finish(item)
    assert (await cabinet.respond(mx, f"/pdf {q.id}")).pdf is None
    code = await accounts.issue(tg, "link")
    await cabinet.respond(mx, "/pair")
    assert code
    await cabinet.respond(mx, code)
    assert "Дмитрий" in (await cabinet.respond(mx, "/profile")).text
    assert (await cabinet.respond(mx, f"/pdf {q.id}")).pdf == b"%PDF-test"
    await cabinet.respond(mx, f"/mail {q.id}")
    assert inbox.sent is None
    email = f"{uuid4()}@example.org"
    await cabinet.respond(mx, "/email")
    await cabinet.respond(mx, "invalid")
    await cabinet.respond(mx, email)
    assert inbox.code
    await cabinet.respond(mx, inbox.code)
    await cabinet.respond(mx, f"/mail {q.id}")
    assert inbox.sent == (email, b"%PDF-test")
    await cabinet.respond(mx, f"/price {q.id}")
    await cabinet.respond(mx, "6100000")
    history = await quotes.list_for_user(owner.id, 5)
    (copy,) = [entry for entry in history if entry.id != q.id]
    (original,) = [entry for entry in history if entry.id == q.id]
    assert original.request_source == "telegram"
    assert copy.request_source == "max"
    assert copy.manual_price_rub == 6100000 and original.result_key == key
    assert await quotes.begin(copy.id, 1)
    await quotes.fail(copy.id, 1, "Ошибка", retry=False)
    await cabinet.respond(tg, f"/retry {copy.id}")
    latest = await quotes.get(copy.id)
    assert latest and latest.status == Status.QUEUED
    assert await quotes.get_daily_usage(owner.id) == 3
    await cabinet.respond(mx, f"/copy {q.id}")
    await cabinet.respond(mx, f"/repeat {q.id}")
    await cabinet.respond(mx, f"/repeat {q.id}")
    assert await quotes.get_daily_usage(owner.id) == 4
    await state.watch(mx, owner.id, q.id)
    pending = await state.claim()
    assert pending and pending.chat == mx
    await cabinet.respond(tg, "/unlink")
    await cabinet.respond(tg, "/disconnect")
    assert not await accounts.member(mx)
    await cabinet.respond(mx, "/register")
    sender.requests.clear()
    await send_document(pending, accounts, quotes, files, sender)
    assert not sender.requests
    assert (await cabinet.respond(mx, f"/pdf {q.id}")).pdf is None


class WebhookProvider(Provider):
    """Подменяет только транспорт и транзакцию HTTP-сценария."""

    def __init__(self, db: AsyncSession, tmp_path: Path) -> None:
        """Делит сессию с изолированной тестовой транзакцией."""
        super().__init__()
        self.db = db
        self.sender = Capture()
        self.storage = LocalFiles(str(tmp_path))

    @provide(scope=Scope.APP, override=True)
    def files(self) -> LocalFiles:
        """Использует только временный каталог теста."""
        return self.storage

    @provide(scope=Scope.REQUEST, override=True)
    def session(self) -> AsyncSession:
        """Не подключается к рабочей базе."""
        return self.db

    @provide(scope=Scope.REQUEST, override=True)
    def delivery(self) -> BotDelivery:
        """Перехватывает все исходящие запросы."""
        return self.sender


async def check_webhook(db: AsyncSession, tmp_path: Path) -> None:
    """Проверяет секрет, ответ кнопкой и подавление дубля через HTTP и настоящую DI."""
    provider = WebhookProvider(db, tmp_path)
    container = make_async_container(ApplicationProvider(), provider)
    app = FastAPI()
    app.include_router(router)
    setup_dishka(container, app)
    uid = randbits(52)
    event: dict[str, JsonValue] = {
        "update_id": uid,
        "callback_query": {
            "id": str(uid),
            "from": {"id": uid},
            "message": {"chat": {"type": "private", "id": uid}},
            "data": "/register",
        },
    }
    path = "/api/auth/bots/telegram"
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://example.org",
        ) as client:
            response = await client.post(path, json=event)
            assert response.status_code == status.HTTP_403_FORBIDDEN
            assert not provider.sender.requests
            reports = TelegramReports(
                async_sessionmaker(),
                TelegramBot(client, SecretStr("fake")),
                "test@example.org",
                "-123",
                time(17),
                "Europe/Samara",
                cabinet=CabinetRelay("https://example.org", SecretStr("test"), uid),
            )
            await reports.handle_update(
                {
                    "update_id": uid + 1,
                    "message": {
                        "chat": {"type": "private", "id": uid + 1},
                        "from": {"id": uid + 1},
                        "text": "/start",
                    },
                }
            )
            assert not provider.sender.requests
            for _ in range(2):
                await reports.handle_update(event)
            replies = [r for r in provider.sender.requests if r.url.path.endswith("/sendMessage")]
            (reply,) = replies
            assert b"/history" in reply.content
            denied = await client.get("/api/auth/access")
            assert denied.status_code == status.HTTP_401_UNAUTHORIZED
            await reports.handle_update(
                {
                    "update_id": uid + 3,
                    "message": {
                        "chat": {"type": "private", "id": uid},
                        "from": {"id": uid},
                        "text": "/start login",
                    },
                },
            )
            code = json.loads(provider.sender.requests[-1].content)["text"].splitlines()[-1]
            path_login = "/api/auth/bot-login"
            cross_site = await client.post(
                path_login,
                json={"code": code},
                headers={"origin": "https://other.example.org"},
            )
            assert cross_site.status_code == status.HTTP_403_FORBIDDEN
            assert (await client.post(path_login, json={"code": code})).is_success
            repeated = await client.post(path_login, json={"code": code})
            assert repeated.status_code == status.HTTP_401_UNAUTHORIZED
            access = (await client.get("/api/auth/access")).json()
            assert access["methods"] == ["telegram"]
            assert [(e["action"], e["method"]) for e in access["events"]] == [
                ("login", "telegram"),
                ("register", "telegram"),
            ]
            await reports.handle_update(
                {
                    "update_id": uid + 2,
                    "message": {
                        "chat": {"type": "private", "id": uid},
                        "from": {"id": uid},
                        "text": "/limits",
                    },
                }
            )
            assert (
                "Сегодня использовано" in json.loads(provider.sender.requests[-1].content)["text"]
            )
    finally:
        await container.close()
