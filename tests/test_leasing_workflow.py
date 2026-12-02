import logging
import sqlite3
from decimal import Decimal
from email.message import EmailMessage
from io import BytesIO
from pathlib import Path

import pytest
from app.core.config import Settings
from app.domain.schemas import CarListing, CarSearchFilters
from app.leasing_worker import poll, poll_with_retry_delay
from app.llm.leasing import MailKind
from app.services.leasing_selection import LeasingCandidate, VatStatus
from app.services.leasing_workflow import (
    prepare_offer,
    prioritize_search_results,
    proposal_features,
    proposal_photos,
    render_offer,
)
from app.services.mailbox import IncomingMail, MailSettings, RetryableSendError
from PIL import Image
from pypdf import PdfReader


@pytest.mark.asyncio
async def test_transient_poll_failure_retries_then_resets(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    async def fake_poll(*args: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise OSError("TLS interrupted")

    monkeypatch.setattr("app.leasing_worker.poll", fake_poll)
    with sqlite3.connect(":memory:") as db:
        assert await poll_with_retry_delay(db, None, Decimal(".22"), Decimal(0), 0) == (1, 30)
        assert await poll_with_retry_delay(db, None, Decimal(".22"), Decimal(0), 1) == (2, 60)
        assert await poll_with_retry_delay(db, None, Decimal(".22"), Decimal(0), 2) == (0, 60)
        assert await poll_with_retry_delay(db, None, Decimal(".22"), Decimal(0), 0, 45) == (0, 45)


def test_offer_uses_listing_photos(monkeypatch: pytest.MonkeyPatch) -> None:
    image = BytesIO()
    Image.new("RGB", (40, 40), "red").save(image, "JPEG")
    calls = []

    def photo(urls: list[str]) -> bytes:
        calls.extend(urls)
        return image.getvalue()

    monkeypatch.setattr("app.services.leasing_workflow.proposal_photo", photo)
    listing = CarListing(
        source="test",
        external_id="1",
        brand="Audi",
        model="A5",
        price=1000000,
        currency="RUB",
        country="RU",
        mileage_km=54,
        photos=["https://example.com/one.jpg", "https://example.com/two.jpg"],
    )
    pdf = render_offer(LeasingCandidate(listing, VatStatus.UNKNOWN, Decimal(0)), Decimal(1420000))
    assert len(calls) == 2
    assert len(PdfReader(BytesIO(pdf)).pages[0].images) >= 2


def test_photo_order_fills_failed_slots_with_available_photos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.services.leasing_workflow.proposal_photo",
        lambda urls: None if urls[0] in {"0", "2"} else urls[0].encode(),
    )
    assert proposal_photos([str(i) for i in range(8)]) == [
        b"1", b"3", b"4", b"5", b"6", b"7",
    ]


def test_complete_match_after_first_thirty_is_prioritized_without_dropping_unknowns() -> None:
    filters = CarSearchFilters(brand="Ford", model="Ranger", color="black", power_hp=250)
    base = dict(source="auto_ru", brand="Ford", model="Ranger", price=1,
                currency="RUB", country="RU")
    listings = [CarListing(external_id=str(i), color="orange", power_hp=243, **base)
                for i in range(31)]
    listings.append(CarListing(external_id="partial", color=None, power_hp=250, **base))
    listings.append(CarListing(external_id="match", color="black", power_hp=250, **base))
    ranked = prioritize_search_results(listings, filters)
    assert ranked[0].external_id == "match"
    assert [item.external_id for item in ranked[1:]] == [item.external_id for item in listings[:-1]]


def test_requested_trim_is_checked_before_cheaper_incomplete_summaries() -> None:
    filters = CarSearchFilters(brand="Lexus", model="RX300", modification="Black Edition",
                               color="black")
    base = dict(source="drom", brand="Lexus", model="RX300", currency="RUB", country="RU")
    listings = [CarListing(external_id="cheap", price=100, **base),
                CarListing(external_id="trim", price=200,
                           extra={"equipment_display": "2.0 AT Black Edition"}, **base)]
    assert prioritize_search_results(listings, filters)[0].external_id == "trim"


@pytest.mark.asyncio
async def test_prepare_offer_selects_cheapest_across_all_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    async def extract(text: str, client: object) -> CarSearchFilters:
        return CarSearchFilters(brand="Audi", model="A8", max_mileage_km=10000, color="black")

    class Provider:
        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            return [
                CarListing(
                    source="test",
                    external_id=str(i),
                    brand="Audi",
                    model="A8",
                    mileage_km=5000,
                    price=900_000 if i == 5 else 1_000_000 + i * 1000,
                    currency="RUB",
                    country="RU",
                    color="black",
                    year=2024,
                    engine_volume_cm3=2000,
                    power_hp=200,
                    fuel_type="petrol",
                    transmission="automatic",
                    photos=[f"https://example.com/{n}.jpg" for n in range(4)],
                    equipment=["a", "b", "c"],
                )
                for i in range(6)
            ]

        async def get_listing(self, listing_id: str) -> CarListing:
            return (await self.search(CarSearchFilters()))[int(listing_id)]

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda name: Provider())
    monkeypatch.setattr("app.services.leasing_workflow.proposal_photo", lambda urls: b"fake")

    async def review(urls: list[str], client: object) -> list[bytes | None]:
        return [b"fake"]

    monkeypatch.setattr("app.services.leasing_workflow.prepare_reviewed_photos", review)

    monkeypatch.setattr(
        "app.services.leasing_workflow.render_offer",
        lambda candidate, total, images: f"{total}".encode(),
    )
    pdf = await prepare_offer(
        "Audi A8",
        Settings(
            llm_api_key="test",
            llm_base_url="https://api.openai.com/v1",
            enabled_providers="auto_ru",
        ),
        Decimal("0.22"),
        Decimal(200000),
    )
    assert pdf is not None
    assert pdf == b"1100000.00"


def test_offer_has_catalog_specs_and_known_vehicle_fields() -> None:
    listing = CarListing(
        source="test", external_id="1", brand="BMW", model="X3", price=8990000,
        currency="RUB", country="RU", fuel_type="petrol",
        extra={"equipment_display": "Premium M Sport", "attributes": {
            "Кузов": "внедорожник", "Руль": "левый", "Привод": "полный"},
            "catalog_specs": {"Колёсная база": "2975 мм", "Клиренс": "214 мм"}},
    )
    pdf = render_offer(LeasingCandidate(listing, VatStatus.INCLUDED, Decimal(0)), Decimal(9190000), [])
    pages = PdfReader(BytesIO(pdf)).pages
    assert len(pages) == 2
    cover = pages[0].extract_text()
    appendix = pages[1].extract_text()
    assert "Premium M Sport" in cover and "внедорожник" in cover and "левый" in cover
    assert "Колёсная база" in appendix and "2975 мм" in appendix and "Клиренс" in appendix
    assert "каталога площадки" in appendix


def test_offer_features_city_new_condition_and_complete_equipment() -> None:
    listing = CarListing(
        source="test", external_id="1", brand="BMW", model="X3", price=8990000,
        currency="RUB", country="RU", city="Самара", fuel_type="petrol",
        equipment=["Диски R20", "Панорамная крыша", "Камера кругового обзора 360°"],
        extra={"vehicle_condition": "new", "attributes": {"Привод": "полный"}},
    )
    assert proposal_features(listing)[:3] == [
        "Полный привод", "Панорамная крыша", "Камера кругового обзора 360°"
    ]
    pdf = render_offer(LeasingCandidate(listing, VatStatus.INCLUDED, Decimal(0)), Decimal(9190000), [])
    pages = PdfReader(BytesIO(pdf)).pages
    assert len(pages) == 2
    cover = pages[0].extract_text()
    appendix = pages[1].extract_text()
    assert "Самара" in cover and "Новый" in cover and "Полный привод" in cover
    assert "Диски R20" in appendix and "Панорамная крыша" in appendix


def test_offer_omits_unknown_trim_and_fills_empty_photo_slots() -> None:
    image = BytesIO()
    Image.new("RGB", (40, 40), "red").save(image, "JPEG")
    listing = CarListing(
        source="drom", external_id="1", brand="BMW", model="X5", price=13950000,
        currency="RUB", country="RU", city="Екатеринбург", transmission="automatic",
        equipment=["Панорамная стеклянная крыша с подсветкой Sky Lounge",
                   "Автодоводчики дверей", "Камеры кругового обзора 360°, передние и задние парктроники",
                   "Подогрев передних и задних сидений, обогрев руля и зеркал",
                   "Внешний и внутренний спортивный пакет M Sport"],
        extra={"attributes": {"Привод": "4WD"}},
    )
    pdf = render_offer(LeasingCandidate(listing, VatStatus.UNKNOWN, Decimal(0)),
                       Decimal(14150000), [image.getvalue(), None])
    cover = PdfReader(BytesIO(pdf)).pages[0].extract_text()
    assert "РФЕкатеринбург" in "".join(cover.split()) and "Город" not in cover
    assert "Комплектация" not in cover and "Не указана" not in cover
    assert "Фото недоступно" not in cover
    assert "Автодоводчики дверей" in cover and "M Sport" in cover


@pytest.mark.asyncio
async def test_prepare_offer_logs_scores_and_rejection_reasons(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def extract(text: str, client: object) -> CarSearchFilters:
        return CarSearchFilters(brand="Audi", model="A8", color="black", budget_rub=100)

    class Provider:
        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            return [
                CarListing(source="test", external_id="wrong-color", brand="Audi", model="A8",
                           price=50, currency="RUB", country="RU", color="white"),
                CarListing(source="test", external_id="over-budget", brand="Audi", model="A8",
                           price=200, currency="RUB", country="RU", color="black"),
            ]

        async def get_listing(self, listing_id: str) -> CarListing:
            return next(item for item in await self.search(CarSearchFilters())
                        if item.external_id == listing_id)

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", lambda name: Provider())
    with caplog.at_level(logging.INFO, logger="app.services.leasing_workflow"):
        result = await prepare_offer(
            "Audi A8", Settings(enabled_providers="auto_ru"), Decimal("0.22"), Decimal(0)
        )
    assert result is None
    assert "id=wrong-color" in caplog.text
    assert "color: requested='black', actual='white'" in caplog.text
    assert "id=over-budget" in caplog.text
    assert "score=0" in caplog.text
    assert "final_price=200.00 budget=100 eligible=False" in caplog.text


@pytest.mark.asyncio
async def test_leasing_search_uses_only_configured_russian_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    async def extract(text: str, client: object) -> CarSearchFilters:
        return CarSearchFilters(brand="Audi", model="A8")

    class Provider:
        async def search(self, filters: CarSearchFilters) -> list[CarListing]:
            assert filters.countries == ["RU"]
            return []

    def provider(name: str) -> Provider:
        calls.append(name)
        return Provider()

    monkeypatch.setattr("app.services.leasing_workflow.extract_request", extract)
    monkeypatch.setattr("app.services.leasing_workflow.get_provider", provider)
    result = await prepare_offer(
        "Audi A8", Settings(enabled_providers="encar,auto.ru,auto_ru,drom,mobile_de"),
        Decimal("0.22"), Decimal(0),
    )
    assert result is None
    assert calls == ["auto_ru", "drom"]


@pytest.mark.asyncio
async def test_outgoing_queue_survives_restart_and_retries_before_smtp_submission(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    class Mailbox:
        settings = MailSettings("ast@example.test", "secret")
        attempts = 0
        sent = []

        def read_after(self, uid: int) -> tuple:
            messages = [IncomingMail(2, "manager@example.test", "Audi", "<a@b>", "Audi A8")]
            return 42, messages if uid < 2 else []

        def send_prepared(self, message: EmailMessage) -> None:
            self.attempts += 1
            self.sent.append(message.as_bytes())
            if self.attempts == 1:
                raise RetryableSendError("network unreachable")

        def archive_sent(self, message: EmailMessage) -> None:
            pass

        def mark_read(self, uid: int, validity: int) -> None:
            pass

    async def immediate(function: object, *args: object, **kwargs: object) -> object:
        return function(*args, **kwargs)

    async def classify(*args: object) -> MailKind:
        return MailKind.REQUEST

    async def prepare(*args: object) -> bytes:
        return b"pdf"

    clock = [1000.0]
    monkeypatch.setattr("app.leasing_worker.asyncio.to_thread", immediate)
    monkeypatch.setattr("app.leasing_worker.time.time", lambda: clock[0])
    monkeypatch.setattr("app.leasing_worker.leasing_client", lambda settings: None)
    monkeypatch.setattr("app.leasing_worker.classify_mail", classify)
    monkeypatch.setattr("app.leasing_worker.prepare_offer", prepare)
    mailbox = Mailbox()
    state = tmp_path / "state.sqlite3"
    with sqlite3.connect(state) as db:
        db.execute("CREATE TABLE cursor (id INTEGER PRIMARY KEY, validity INTEGER, uid INTEGER)")
        db.execute("CREATE TABLE messages (message_id TEXT PRIMARY KEY, uid INTEGER, status TEXT)")
        db.execute("INSERT INTO cursor VALUES (1,42,1)")
        await poll(db, mailbox, Decimal("0.22"), Decimal(0))
        assert db.execute("SELECT state, attempts FROM pending_outgoing").fetchall() == [("queued", 1)]
    with sqlite3.connect(state) as db:
        await poll(db, mailbox, Decimal("0.22"), Decimal(0))
        assert mailbox.attempts == 1
        clock[0] += 30
        await poll(db, mailbox, Decimal("0.22"), Decimal(0))
        assert mailbox.attempts == 2
        assert mailbox.sent[0] == mailbox.sent[1]
        assert db.execute("SELECT status FROM messages").fetchone()[0] == "sent"
        assert db.execute("SELECT count(*) FROM pending_outgoing").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_poll_sends_once_and_persists(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeMailbox:
        settings = MailSettings("ast@example.test", "secret")
        sent: list[tuple] = []
        marked: list[tuple] = []

        def read_after(self, uid: int) -> tuple:
            return 42, [IncomingMail(2, "manager@example.test", "Audi", "<a@b>", "Audi A8")]

        def send_prepared(self, *args: object) -> EmailMessage:
            self.sent.append(args)
            message = EmailMessage()
            message["Message-ID"] = "<reply@example.test>"
            message.set_content("КП")
            return message

        def archive_sent(self, message: EmailMessage) -> None:
            pass

        def mark_read(self, uid: int, validity: int) -> None:
            self.marked.append((uid, validity))

    async def prepare(*args: object) -> bytes:
        return b"pdf"

    async def classify(*args: object) -> MailKind:
        return MailKind.REQUEST

    monkeypatch.setattr("app.leasing_worker.leasing_client", lambda settings: None)
    monkeypatch.setattr("app.leasing_worker.classify_mail", classify)
    monkeypatch.setattr("app.leasing_worker.prepare_offer", prepare)
    mailbox = FakeMailbox()
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE cursor (id INTEGER PRIMARY KEY, validity INTEGER, uid INTEGER)")
        db.execute("CREATE TABLE messages (message_id TEXT PRIMARY KEY, uid INTEGER, status TEXT)")
        db.execute("INSERT INTO cursor VALUES (1,42,1)")
        await poll(db, mailbox, Decimal("0.22"), Decimal(200000))
        await poll(db, mailbox, Decimal("0.22"), Decimal(200000))
        assert len(mailbox.sent) == 1
        assert mailbox.marked == [(2, 42)]
        assert db.execute("SELECT status FROM messages").fetchone()[0] == "sent"


@pytest.mark.asyncio
async def test_failed_mark_as_read_retries_without_resending(monkeypatch: pytest.MonkeyPatch) -> None:
    class Mailbox:
        settings = MailSettings("ast@example.test", "secret")
        sent = 0
        mark_attempts = 0

        def read_after(self, uid: int) -> tuple:
            messages = [IncomingMail(2, "manager@example.test", "Audi", "<a@b>", "Audi A8")]
            return 42, messages if uid < 2 else []

        def send_prepared(self, *args: object) -> EmailMessage:
            self.sent += 1
            message = EmailMessage()
            message["Message-ID"] = "<reply@example.test>"
            message.set_content("КП")
            return message

        def archive_sent(self, message: EmailMessage) -> None:
            pass

        def mark_read(self, uid: int, validity: int) -> None:
            self.mark_attempts += 1
            if self.mark_attempts == 1:
                raise OSError("temporary IMAP failure")

    async def prepare(*args: object) -> bytes:
        return b"pdf"

    async def classify(*args: object) -> MailKind:
        return MailKind.REQUEST

    monkeypatch.setattr("app.leasing_worker.leasing_client", lambda settings: None)
    monkeypatch.setattr("app.leasing_worker.classify_mail", classify)
    monkeypatch.setattr("app.leasing_worker.prepare_offer", prepare)
    mailbox = Mailbox()
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE cursor (id INTEGER PRIMARY KEY, validity INTEGER, uid INTEGER)")
        db.execute("CREATE TABLE messages (message_id TEXT PRIMARY KEY, uid INTEGER, status TEXT)")
        db.execute("INSERT INTO cursor VALUES (1,42,1)")
        await poll(db, mailbox, Decimal("0.22"), Decimal(0))
        assert db.execute("SELECT uid FROM pending_read_flags").fetchall() == [(2,)]
        await poll(db, mailbox, Decimal("0.22"), Decimal(0))
        assert db.execute("SELECT uid FROM pending_read_flags").fetchall() == []
        assert mailbox.sent == 1 and mailbox.mark_attempts == 2


@pytest.mark.asyncio
async def test_failed_sent_copy_retries_without_resending(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    class Mailbox:
        settings = MailSettings("ast@example.test", "secret")
        sent = 0
        archive_attempts = 0

        def read_after(self, uid: int) -> tuple:
            messages = [IncomingMail(2, "manager@example.test", "Audi", "<a@b>", "Audi A8")]
            return 42, messages if uid < 2 else []

        def send_prepared(self, *args: object) -> EmailMessage:
            self.sent += 1
            message = EmailMessage()
            message["Message-ID"] = "<reply@example.test>"
            message.set_content("КП")
            message.add_attachment(b"pdf", maintype="application", subtype="pdf", filename="offer.pdf")
            return message

        def archive_sent(self, message: EmailMessage) -> None:
            self.archive_attempts += 1
            assert list(message.iter_attachments())[0].get_payload(decode=True) == b"pdf"
            if self.archive_attempts == 1:
                raise OSError("temporary IMAP failure")

        def mark_read(self, uid: int, validity: int) -> None:
            pass

    async def prepare(*args: object) -> bytes:
        return b"pdf"

    async def classify(*args: object) -> MailKind:
        return MailKind.REQUEST

    monkeypatch.setattr("app.leasing_worker.leasing_client", lambda settings: None)
    monkeypatch.setattr("app.leasing_worker.classify_mail", classify)
    monkeypatch.setattr("app.leasing_worker.prepare_offer", prepare)
    mailbox = Mailbox()
    state = tmp_path / "state.sqlite3"
    with sqlite3.connect(state) as db:
        db.execute("CREATE TABLE cursor (id INTEGER PRIMARY KEY, validity INTEGER, uid INTEGER)")
        db.execute("CREATE TABLE messages (message_id TEXT PRIMARY KEY, uid INTEGER, status TEXT)")
        db.execute("INSERT INTO cursor VALUES (1,42,1)")
        await poll(db, mailbox, Decimal("0.22"), Decimal(0))
        assert db.execute("SELECT count(*) FROM pending_sent_copies").fetchone()[0] == 1
    with sqlite3.connect(state) as db:
        await poll(db, mailbox, Decimal("0.22"), Decimal(0))
        assert db.execute("SELECT count(*) FROM pending_sent_copies").fetchone()[0] == 0
        assert mailbox.sent == 1 and mailbox.archive_attempts == 2


@pytest.mark.asyncio
async def test_ambiguous_smtp_failure_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    class FailingMailbox:
        settings = MailSettings("ast@example.test", "secret")
        attempts = 0

        def read_after(self, uid: int) -> tuple:
            return 42, [IncomingMail(2, "manager@example.test", "Audi", "<a@b>", "Audi A8")]

        def send_prepared(self, *args: object) -> None:
            self.attempts += 1
            raise OSError("connection lost after SMTP submission")

    async def prepare(*args: object) -> bytes:
        return b"pdf"

    async def classify(*args: object) -> MailKind:
        return MailKind.REQUEST

    monkeypatch.setattr("app.leasing_worker.leasing_client", lambda settings: None)
    monkeypatch.setattr("app.leasing_worker.classify_mail", classify)
    monkeypatch.setattr("app.leasing_worker.prepare_offer", prepare)
    mailbox = FailingMailbox()
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE cursor (id INTEGER PRIMARY KEY, validity INTEGER, uid INTEGER)")
        db.execute("CREATE TABLE messages (message_id TEXT PRIMARY KEY, uid INTEGER, status TEXT)")
        db.execute("INSERT INTO cursor VALUES (1,42,1)")
        await poll(db, mailbox, Decimal("0.22"), Decimal(200000))
        await poll(db, mailbox, Decimal("0.22"), Decimal(200000))
        assert mailbox.attempts == 1
        assert (
            db.execute("SELECT status FROM messages").fetchone()[0] == "failed_or_delivery_unknown"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [MailKind.OTHER, MailKind.UNCERTAIN])
async def test_non_request_does_not_search_or_send(
    monkeypatch: pytest.MonkeyPatch, kind: MailKind
) -> None:
    class FakeMailbox:
        settings = MailSettings("ast@example.test", "secret")

        def read_after(self, uid: int) -> tuple:
            return 42, [IncomingMail(2, "sender@example.test", "News", "<x@y>", "Hello")]

        def send_prepared(self, *args: object) -> None:
            pytest.fail("Should not send a reply")

    async def classify(*args: object) -> MailKind:
        return kind

    async def prepare(*args: object) -> bytes:
        pytest.fail("Should not start a search")

    monkeypatch.setattr("app.leasing_worker.leasing_client", lambda settings: None)
    monkeypatch.setattr("app.leasing_worker.classify_mail", classify)
    monkeypatch.setattr("app.leasing_worker.prepare_offer", prepare)
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE cursor (id INTEGER PRIMARY KEY, validity INTEGER, uid INTEGER)")
        db.execute("CREATE TABLE messages (message_id TEXT PRIMARY KEY, uid INTEGER, status TEXT)")
        db.execute("INSERT INTO cursor VALUES (1,42,1)")
        await poll(db, FakeMailbox(), Decimal("0.22"), Decimal(200000))
        status = db.execute("SELECT status FROM messages").fetchone()[0]
        assert status == ("ignored_other" if kind == MailKind.OTHER else "classification_uncertain")
