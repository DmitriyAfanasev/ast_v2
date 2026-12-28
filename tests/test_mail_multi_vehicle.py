"""Подбор нескольких автомобилей из одной заявки без доступа к почте и площадкам."""

import json
from decimal import Decimal
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pymupdf
import pytest
from app.core.config import OfferPricing, Settings
from app.domain.schemas import CarListing, CarSearchFilters
from app.llm.leasing import extract_requests
from app.mail.store import ClaimedMail, MailStore
from app.mail.worker import MailProcessing, process_message
from app.providers.base import ProviderRequestRejected
from app.services import leasing_workflow
from app.services.leasing_selection import LeasingCandidate
from app.services.mailbox import IncomingMail, Mailbox, MailSettings
from app.services.photo_review import ReviewedPhotos

GLE = "Mercedes-Benz GLE Coupe от 2024 года, от 300 л.с., до 13 млн с НДС"
CAYENNE = "Porsche Cayenne Coupe от 2025 года"
SHARED = "Оба в Москве"
MESSAGE = IncomingMail(
    3615,
    "buyer@example.org",
    "Два автомобиля",
    "<cars@example.org>",
    f"1. {GLE}\n2. {CAYENNE}\n{SHARED}",
)


def _extraction() -> str:
    """Возвращает условия двух позиций, оставляя проверку мощности текстовому правилу."""
    return json.dumps(
        {
            "vehicles": [
                {
                    "brand": "Mercedes-Benz",
                    "model": "GLE Coupe",
                    "year_from": 2024,
                    "budget_rub": 13_000_000,
                    "city": "Москва",
                    "fragments": [GLE, SHARED],
                },
                {
                    "brand": "Porsche",
                    "model": "Cayenne Coupe",
                    "year_from": 2025,
                    "city": "Москва",
                    "fragments": [CAYENNE, SHARED],
                },
            ],
        }
    )


def _render(candidate: LeasingCandidate, total: Decimal, images: ReviewedPhotos) -> bytes:
    """Печатает марку найденного автомобиля на странице для проверки порядка документов."""
    with pymupdf.open() as document:
        document.new_page().insert_text((50, 50), candidate.listing.brand)
        return document.tobytes()


def _pages(content: bytes) -> list[str]:
    """Читает все страницы вложения или файла из истории."""
    with pymupdf.open(stream=content, filetype="pdf") as document:
        return [page.get_text().strip() for page in document]


@pytest.mark.usefixtures("offline_engine_catalog")
@pytest.mark.parametrize("failure", [None, "first", "second", "both", "limit"])
async def test_independent_offers_in_one_reply(
    monkeypatch: pytest.MonkeyPatch,
    failure: str | None,
) -> None:
    """Разделяет склеенные марки, сохраняет готовые КП и не отправляет пустой ответ."""
    extractor = AsyncMock()
    extractor.complete.side_effect = [
        '{"brand":"Mercedes-Benz или Porsche","model":"GLE Coupe или Cayenne Coupe"}',
        _extraction(),
    ]
    monkeypatch.setattr(leasing_workflow, "leasing_client", Mock(return_value=extractor))
    monkeypatch.setattr(leasing_workflow, "render_offer", _render)
    monkeypatch.setattr(
        leasing_workflow,
        "prepare_reviewed_photos",
        AsyncMock(return_value=ReviewedPhotos([b"x"])),
    )
    searches: list[CarSearchFilters] = []
    listings: dict[str, CarListing] = {}

    async def search(filters: CarSearchFilters) -> list[CarListing]:
        """Возвращает карточки с разной мощностью либо моделирует сбой одной позиции."""
        searches.append(filters)
        first = filters.brand == "Mercedes-Benz"
        if first and failure == "first":
            raise ProviderRequestRejected("Отказ", status_code=404)
        if failure == "both" or (not first and failure in {"second", "limit"}):
            return []
        key = "123" if first else "456"
        price = 10_900_000 if first else 10_000_000
        if failure == "limit":
            price = 12_000_000  # С наценкой и НДС получится 15 079 200 ₽.
        assert filters.brand and filters.model
        listings[key] = CarListing(
            source="auto_ru",
            external_id=key,
            brand=filters.brand,
            model=filters.model,
            year=2025,
            power_hp=Decimal(350 if first else 250),
            city="Москва",
            mileage_km=5,
            price=Decimal(price),
            currency="RUB",
            country="RU",
            equipment=["Климат-контроль"],
            photos=["https://example.org/car.jpg"],
        )
        return [listings[key]]

    provider = Mock(
        search=AsyncMock(side_effect=search),
        get_listing=AsyncMock(side_effect=listings.__getitem__),
    )
    processing = MailProcessing(
        Settings.model_construct(enabled_providers="auto_ru"),
        OfferPricing.model_construct(),
        AsyncMock(),
        provider_factory=lambda _: provider,
    )
    store = Mock(spec=MailStore)
    mailbox = Mailbox(MailSettings("office@example.org", "test"))
    claim = ClaimedMail(MESSAGE, 7, uuid4(), confirmed_request=True)
    await process_message(store, mailbox, claim, processing)

    gle, cayenne = (next(s for s in searches if s.brand == b) for b in ("Mercedes-Benz", "Porsche"))
    assert (gle.year_from, gle.power_hp, gle.city) == (2024, 300, "Москва")
    assert (cayenne.year_from, cayenne.power_hp, cayenne.city) == (2025, None, "Москва")
    assert CAYENNE not in gle.search_request and GLE not in cayenne.search_request
    if failure in {"both", "limit"}:
        store.queue_reply.assert_not_awaited()
        assert store.finish_message.await_args.args[1] == "no_offer"
        reason = store.finish_message.await_args.kwargs["processing_error"]
        assert "Mercedes-Benz" in reason and "Porsche" in reason
        if failure == "limit":
            assert "выше бюджета на 15%" in reason
        return
    store.queue_reply.assert_awaited_once()
    _, raw, text, history_pdf = store.queue_reply.await_args.args
    outgoing = BytesParser(_class=EmailMessage, policy=policy.default).parsebytes(raw)
    assert outgoing["In-Reply-To"] == MESSAGE.message_id
    attachments = list(outgoing.iter_attachments())
    expected = ["Mercedes-Benz", "Porsche"]
    if failure:
        expected.pop(0 if failure == "first" else 1)
        assert "Пока не удалось" in text
    assert "Mercedes-Benz" in text and "Porsche" in text
    notice = "Mercedes-Benz GLE Coupe — 13 696 940 ₽ с НДС. Это на 696 940 ₽ выше бюджета 13 000 000 ₽."
    assert text.count("выше бюджета") == (0 if failure == "first" else 1)
    if failure != "first":
        assert notice in text
        assert notice in store.queue_reply.await_args.kwargs["search_summary"]
    assert len({part.get_filename() for part in attachments}) == len(expected)
    assert [_pages(part.get_content()) for part in attachments] == [[brand] for brand in expected]
    assert _pages(history_pdf) == expected


async def test_district_is_scoped_to_its_vehicle() -> None:
    """Восстанавливает округ только для автомобиля из соответствующего фрагмента письма."""
    first = "Toyota RAV4 Luxury Edition 2.0 CVT AWD XA60, ЦФО территориально"
    second = "BMW X5 по всей России"
    client = AsyncMock()
    client.complete.return_value = json.dumps(
        {
            "vehicles": [
                {"brand": "Toyota", "model": "RAV4", "fragments": [first]},
                {"brand": "BMW", "model": "X5", "fragments": [second]},
            ],
        },
    )
    toyota, bmw = await extract_requests(f"{first}\n{second}", client)
    assert toyota is not None and toyota.city == "ЦФО"
    assert bmw is not None and bmw.city is None


async def test_bad_position_does_not_replace_valid_alternatives() -> None:
    """Нераспознанная позиция не мешает одному поиску по двум допустимым моделям BMW."""
    client = AsyncMock()
    client.complete.return_value = (
        '{"vehicles":[{"brand":"Audi"},{"brand":"BMW","model":"X5 или X6"}]}'
    )
    invalid, valid = await extract_requests("1. Audi\n2. BMW X5 или X6", client)
    assert invalid is None
    assert valid is not None and valid.model == "X5 или X6"
