"""Проверки стыка каталога готовых КП с почтой, площадками и авторизацией."""

import io
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import asyncpg
import httpx
import pymupdf
import pytest
from app.accounts.models import SessionUser
from app.accounts.ports import SessionAccounts
from app.api.main import app
from app.core.config import Settings
from app.core.security import COOKIE_NAME
from app.domain.schemas import CarSearchFilters
from app.mail.store import MailStore
from app.mail.worker import MailPricing, MailProcessing, process_message
from app.providers.base import ProviderAccessRestricted, ProviderFailure
from app.providers.playwright_pages import VisibleAutoRuLoader
from app.providers.selenium_pages import SeleniumPageLoader
from app.ready import store
from app.ready.demand import ZONE, MailSample, Override, history, import_mail
from app.ready.demo import DEMO_TERMS, MERCEDES, DemoFeed
from app.ready.documents import issue
from app.ready.marketplaces import Parsers, restriction
from app.ready.models import Profile, Snapshot, fingerprint
from app.ready.overview import Catalog, Offer
from app.ready.preview import preview_jpeg
from app.ready.selection import Page, select_offers
from app.ready.sources import Config, Policy
from app.ready.worker import Worker
from app.services.mailbox import IncomingMail, Mailbox
from app.services.photo_review import ReviewedPhotos
from fastapi import status
from PIL import Image
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

DB = os.getenv("TEST_MAIL_DATABASE_URL")


@pytest.mark.skipif(not DB, reason="Нужен выделенный PostgreSQL")
async def test_sunday_collection_uses_samara_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Не запускает сбор в будни и до 09:00, повторяет его в следующее воскресенье."""
    assert DB
    sunday = datetime(2026, 12, 27, 9, tzinfo=ZONE)
    policy = Policy(
        schedule=True,
        overrides=[Override(profile=MERCEDES, reason="Тест")],
        first_day=sunday.date(),
    )
    (tmp_path / "policy.json").write_text(policy.model_dump_json(), encoding="utf-8")
    monkeypatch.setenv("LEASING_MARKUP_RUB", "100000")
    monkeypatch.setenv("READY_START", "09:00")
    monkeypatch.setenv("READY_WEEKLY", "08:30")
    config = Config(root=tmp_path, avtonika_sources=["avito"], limit=1)
    db = await asyncpg.connect(DB)
    transaction = db.transaction()
    await transaction.start()
    try:
        now = sunday
        worker = Worker(db, Mock(), config, DemoFeed(sunday), lambda: now)
        query = "SELECT day FROM ready.runs WHERE profile=$1 ORDER BY day"
        for offset in (
            timedelta(days=-7),
            timedelta(minutes=-1),
            timedelta(),
            timedelta(hours=5),
            timedelta(hours=15),
            timedelta(days=1, hours=3),
            timedelta(days=6),
            timedelta(days=7),
        ):
            now = (sunday + offset).astimezone(UTC)
            await worker.tick()
            days = [r["day"] for r in await db.fetch(query, MERCEDES.id)]
            expected = [sunday.date() + timedelta(days=d) for d in (0, 7) if offset.days >= d]
            assert days == expected
    finally:
        await transaction.rollback()
        await db.close()


@pytest.mark.skipif(not DB, reason="Нужен выделенный PostgreSQL")
async def test_weekly_catalog_respects_printed_expiry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Сохраняет новые КП после суток и ограничивает их возрастом объявления и сроком PDF."""
    assert DB
    monkeypatch.chdir(tmp_path)
    now = datetime.now(UTC)
    checked = now - timedelta(days=3)
    feed = DemoFeed(checked)
    page = await feed.read("avito", MERCEDES, "")
    assert page.data
    for car in [*page.data.results, *page.data.checks]:
        if car.external_id == "A1":
            car.published = checked - timedelta(days=26)
    selection = select_offers([page], MERCEDES, DEMO_TERMS, set(), checked)
    db = await asyncpg.connect(DB)
    transaction = db.transaction()
    await transaction.start()
    try:
        await store.refresh(db, checked, [Override(profile=MERCEDES, reason="Тест")], 1)
        (run,) = await store.schedule(db, checked, DEMO_TERMS)
        job = await store.claim(db, run, checked)
        assert job
        docs = issue(selection, MERCEDES, DEMO_TERMS, run, feed)
        assert len(docs) == 3
        assert min(d.expires for d in docs) == checked + timedelta(days=4)
        assert max(d.expires - d.checked for d in docs) == timedelta(days=7)
        await store.observe(db, job, selection, checked)
        await store.stage(db, job, selection, docs, checked)
        assert await store.publish(db, job, checked)
        await store.cleanup(db, now, True)
        query = "SELECT expires FROM ready.current_offers WHERE run=$1 ORDER BY position"
        assert [r["expires"] for r in await db.fetch(query, run)] == [d.expires for d in docs]
        await db.execute("UPDATE ready.documents SET valid_until=NULL WHERE run=$1", run)
        assert not await db.fetch(query, run)
    finally:
        await transaction.rollback()
        await db.close()


@pytest.mark.skipif(not DB, reason="Нужен выделенный PostgreSQL")
async def test_mail_snapshot_does_not_duplicate_or_replace_recorded_demand() -> None:
    """Повторный импорт и уточнённые условия из БД сохраняют один голос за модель."""
    assert DB
    now = datetime.now(UTC)
    key = fingerprint(str(uuid4()))
    sample = MailSample(id=key, occurred=now, items=[Profile(brand="Mazda", model="CX-5")])
    db = await asyncpg.connect(DB)
    transaction = db.transaction()
    await transaction.start()
    try:
        assert await import_mail(db, [sample], now, False) == 1
        assert await import_mail(db, [sample, sample], now, True) == 1
        await db.execute(
            """UPDATE ready.demand SET quality=3,
            items='[{"brand":"Mazda","model":"CX-5","year_from":2025}]' WHERE id=$1""",
            key,
        )
        assert await import_mail(db, [sample], now, True) == 0
        events = [event for event in await history(db, now) if event.id == key]
        assert len(events) == 1 and events[0].items[0].year_from == 2025
    finally:
        await transaction.rollback()
        await db.close()


@pytest.mark.skipif(not DB, reason="Нужен выделенный PostgreSQL")
async def test_catalog_keeps_original_mail_filters_when_search_expands(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Сохраняет исходную комплектацию в статистике и не переносит туда текст письма."""
    assert DB
    monkeypatch.chdir(tmp_path)
    engine = create_async_engine(DB.replace("postgresql://", "postgresql+asyncpg://", 1))
    address = f"catalog-{uuid4()}@example.org"
    message = IncomingMail(1, "buyer@example.org", "Поиск", "abc", "Служебное примечание")
    classifier = AsyncMock()
    classifier.complete.return_value = '{"kind":"request"}'
    filters = CarSearchFilters(brand="Toyota", model="Fortuner", year_from=2026, trim="Luxury")
    monkeypatch.setattr(
        "app.services.leasing_workflow._extract_filters", AsyncMock(return_value=filters),
    )
    source = Mock(search=AsyncMock(return_value=[]))
    processing = MailProcessing(
        Settings(enabled_providers="drom"),
        MailPricing(leasing_markup_rub=Decimal(0)),
        classifier,
        provider_factory=lambda _: source,
    )
    try:
        async with engine.connect() as connection:
            await connection.begin()
            async with AsyncSession(
                connection, join_transaction_mode="create_savepoint", expire_on_commit=False,
            ) as session:
                store = MailStore(session, address)
                await store.ensure_cursor()
                await store.initialize_cursor(7, 0)
                await store.ingest(7, [message])
                claim = await store.claim_message(7)
                assert claim is not None
                await process_message(store, Mock(spec=Mailbox), claim, processing)
                record = (await session.execute(
                    text("SELECT items, outcome FROM ready.demand WHERE id=:key"),
                    {"key": fingerprint(address + "\x1f" + message.message_id)},
                )).one()
                assert record.outcome == "no_offer"
                profile, = record.items
                assert (profile["model"], profile["trim"]) == ("Fortuner", "Luxury")
                assert message.text not in str(profile)
    finally:
        await engine.dispose()


async def test_catalog_honors_browser_retry_after() -> None:
    """При ограничении Авто.ру сохраняет категорию отказа и срок паузы для сборщика."""
    url = "https://auto.ru/cars/"
    context = AsyncMock()
    page = context.new_page.return_value
    page.url = url
    page.title.return_value = ""
    page.goto.return_value = Mock(status=429, headers={"retry-after": "7200"})
    guard = SeleniumPageLoader(host="auto.ru", label="Auto.ru")
    with pytest.raises(ProviderAccessRestricted) as error:
        await VisibleAutoRuLoader()._load_page(context, guard, url, set())
    now = datetime.now(UTC)
    result = restriction("auto_ru", "Москва", error.value, now)
    assert error.value.reason == ProviderFailure.HTTP
    assert result.status == "blocked" and result.pause == now + timedelta(hours=2)


async def test_ready_pdf_retains_reference_for_matching_equipment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    dishka_overrides: Callable[[dict[type, object]], None],
) -> None:
    """Выбирает точный аналог и раскрывает ссылки на обе машины только администратору."""
    monkeypatch.chdir(tmp_path)
    now = datetime.now(UTC)
    feed = DemoFeed(now)
    terms = DEMO_TERMS.model_copy(update={"parsers": ["auto_ru"]})
    target = feed.card("target", 18000000, "Москва", equipment=["Массаж"])
    donor = feed.card("donor", 19000000, "Самара")
    cars = [
        target,
        feed.card("other", 18100000, "Москва", trim="Luxury"),
        feed.card("year", 18200000, "Москва", year=now.year - 1),
        feed.card("power", 18300000, "Москва", power_hp=503),
        donor,
    ]
    snapshot = Snapshot(
        results=cars,
        checks=[c.model_copy(update={"observed": now}) for c in cars],
        galleries={"target": ["https://example.org/target.jpg"]},
    )
    pages = [Page("auto_ru", "", "ok", snapshot)]
    selection = select_offers(pages, MERCEDES, terms, set(), now)
    parsers = Parsers(Config(root=tmp_path), Settings(), Mock(), lambda: now)
    monkeypatch.setattr(
        "app.ready.marketplaces.prepare_reviewed_photos",
        AsyncMock(return_value=ReviewedPhotos([feed.image], verified_body_color="black")),
    )
    photos = await parsers.review(selection, MERCEDES, pages, terms)
    documents = issue(selection, MERCEDES, terms, 1, feed, photos)
    assert len(documents) == 1, selection.summary()
    (document,) = documents
    assert document.price == target.price and document.info.city == target.city
    assert target.equipment == ["Массаж"]
    offer = Offer(
        **document.info.model_dump(),
        run=1,
        position=1,
        checked=document.checked,
        expires=document.expires,
        total=document.total,
    )
    user: SessionUser = {
        "id": uuid4(),
        "email": "manager@example.org",
        "roles": ["manager"],
        "permissions": ["ready.offers.read"],
    }
    catalog = AsyncMock(spec=Catalog)
    catalog.current.return_value = [offer]
    catalog.file.return_value = document.content
    accounts = Mock(get_user=AsyncMock(return_value=user))
    dishka_overrides({SessionAccounts: accounts, Catalog: catalog})
    url = "/api/ready-offers"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        client.cookies.set(COOKIE_NAME, "reader")
        for admin in (True, False):
            user["roles"] = ["admin"] if admin else ["manager"]
            (item,) = (await client.get(url)).json()
            if admin:
                assert item["url"] == target.url and item["source"] == "auto_ru"
                assert item["coverage"]
            else:
                assert not {"source", "coverage", "url"}.intersection(item)
            content = (await client.get(url + "/1/1/pdf")).content
            with pymupdf.open(stream=content, filetype="pdf") as pdf:
                body = " ".join(pdf[0].get_text().split())
                assert "Массаж" in body and "Датчик дождя" in body
                assert "Оснащение аналогичной версии" in body
                links = [link.get("uri") for page in pdf for link in page.get_links()]
                if admin:
                    assert donor.url in links
                else:
                    assert "Источник" not in body and donor.url not in links
                    assert donor.url.encode() not in content


def test_preview_shows_cover_instead_of_logo_or_gallery() -> None:
    """Выбирает главное фото по размеру на странице, даже если у логотипа больше пикселей."""
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=600, height=850)
        for size, color, rect in (
            (1000, "red", (20, 10, 52, 42)),
            (400, "green", (170, 45, 600, 330)),
            (500, "blue", (20, 425, 120, 500)),
        ):
            photo = io.BytesIO()
            Image.new("RGB", (size, size), color).save(photo, format="PNG")
            page.insert_image(rect, stream=photo.getvalue(), keep_proportion=False)
        preview = preview_jpeg(pdf.tobytes())
    assert preview
    with Image.open(io.BytesIO(preview)) as image:
        pixel = image.convert("RGB").getpixel((0, 0))
        assert isinstance(pixel, tuple)
        red, green, blue = pixel
        assert image.format == "JPEG" and green > max(red, blue)


async def test_catalog_read_permission_does_not_allow_collection(
    dishka_overrides: Callable[[dict[type, object]], None],
) -> None:
    """Читатель видит каталог без возможности запустить сбор за счёт компании."""
    user: SessionUser = {
        "id": uuid4(), "email": "operator@example.org", "roles": [], "permissions": [],
    }
    catalog = AsyncMock(spec=Catalog)
    catalog.current.return_value = []
    catalog.market.return_value = []
    catalog.preview.return_value = None
    catalog.enqueue.return_value = 2
    accounts = Mock(get_user=AsyncMock(return_value=user))
    dishka_overrides({SessionAccounts: accounts, Catalog: catalog})
    url = "/api/ready-offers"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        client.cookies.set(COOKIE_NAME, "operator")
        assert (await client.get(url)).status_code == status.HTTP_403_FORBIDDEN
        assert (await client.get(url + "/market")).status_code == status.HTTP_403_FORBIDDEN
        photo = url + "/1/1/cover"
        assert (await client.get(photo)).status_code == status.HTTP_403_FORBIDDEN
        user["permissions"].append("ready.offers.read")
        assert (await client.get(photo)).status_code == status.HTTP_404_NOT_FOUND
        assert (await client.get(url)).json() == []
        assert (await client.get(url + "/market")).json() == []
        assert (await client.post(url + "/run")).status_code == status.HTTP_403_FORBIDDEN
        user["roles"].append("admin")
        result = await client.post(url + "/run")
        assert result.status_code == status.HTTP_202_ACCEPTED and result.json()["queued"] == 2
