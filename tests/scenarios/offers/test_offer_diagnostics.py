import json
import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Never

import pytest
from app.core.config import Settings
from app.core.logging import JsonFormatter
from app.domain.markup import Markup
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.cache import AnalysisCache
from app.offers.contracts import NoPreparedOffer
from app.offers.ports import GalleryClient, OfferAdapters, StructuredClient
from app.services.offer_workflow import prepare_offer
from app.services.photo_review import ReviewedPhotos
from support.offers import NO_MARKUP

pytestmark = pytest.mark.usefixtures("offline_engine_catalog")


@dataclass
class ListingProvider:
    """Выдаёт карточки и при необходимости воспроизводит отказ одной загрузки.

    :ivar listings: Выдача до проверки подробных карточек.
    :ivar failure: Ошибка первой карточки или None для успешной загрузки всех.
    :cvar name: Идентификатор площадки.
    """

    listings: list[CarListing]
    failure: type[Exception] | None = None
    name = "auto_ru"

    async def search(self, filters: CarSearchFilters) -> list[CarListing]:
        """Возвращает выдачу для проверки отбора.

        :param filters: Условия поиска.
        :returns: Кандидаты до проверки подробных карточек.
        """
        return self.listings

    async def get_listing(self, listing_id: str) -> CarListing:
        """Читает подробную карточку по идентификатору.

        :param listing_id: Идентификатор объявления из выдачи.
        :returns: Карточка выбранного объявления.
        :raises Exception: Заданный сбой чтения первой карточки.
        """
        if self.failure and listing_id == self.listings[0].external_id:
            raise self.failure("личная переписка")
        return next(item for item in self.listings if item.external_id == listing_id)


@pytest.mark.asyncio
async def test_prepare_offer_logs_scores_and_rejection_reasons(
    adapters: OfferAdapters,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Проверяет причины отказа и скрытие бюджета в журнале.

    :param adapters: Управляемые зависимости подбора.
    :param caplog: Журнал событий заявки.
    """

    listings = [
        CarListing(
            source="test",
            external_id="wrong-color",
            brand="Audi",
            model="A8",
            price=50,
            currency="RUB",
            country="RU",
            year=datetime.now().year,
            color="white",
        ),
        CarListing(
            source="test",
            external_id="over-budget",
            brand="Audi",
            model="A8",
            price=200,
            currency="RUB",
            country="RU",
            year=datetime.now().year,
            color="black",
        ),
    ]

    adapters.provider = lambda name: ListingProvider(listings)
    with caplog.at_level(logging.INFO, logger="app.services"):
        with pytest.raises(NoPreparedOffer, match="оснащение"):
            await prepare_offer(
                CarSearchFilters(brand="Audi", model="A8", color="black", budget_rub=302),
                Settings(enabled_providers="auto_ru"),
                Decimal("0.22"),
                Markup(Decimal(50), Decimal(0)),
                adapters=adapters,
            )
    assert "id=wrong-color" in caplog.text
    assert "rejected: ['color']" in caplog.text
    assert "id=over-budget" in caplog.text
    assert "score=0" in caplog.text
    assert "final_price=305.00 within_budget=False" in caplog.text
    assert "budget=302" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError, KeyError])
async def test_logs_detail_failures_and_photo_rejection_with_listing_context(
    adapters: OfferAdapters,
    caplog: pytest.LogCaptureFixture,
    failure: type[Exception],
) -> None:
    """Сохраняет следующую карточку и диагностирует сбои без текста письма.

    :param adapters: Управляемые зависимости подбора.
    :param caplog: Журнал событий заявки.
    :param failure: Отказ внешней операции или внутренняя ошибка адаптера.
    """
    year = datetime.now().year
    listings = [
        CarListing(
            source="auto_ru",
            external_id="bad-detail",
            source_url="https://example.com/1",
            brand="Mazi",
            model="A8",
            price=100,
            currency="RUB",
            country="RU",
            year=year,
        ),
        CarListing(
            source="auto_ru",
            external_id="bad-photo",
            source_url="https://example.com/2",
            brand="Audi",
            model="A8",
            price=200,
            currency="RUB",
            country="RU",
            year=year,
            description_original="Описание автомобиля",
            equipment=["Климат-контроль"],
        ),
    ]

    async def review(urls: list[str], client: GalleryClient) -> ReviewedPhotos:
        """Отклоняет галерею без доступной обложки.

        :param urls: Ссылки на фотографии.
        :param client: Клиент проверки снимков.
        :returns: Пустая галерея с причиной отказа.
        """
        return ReviewedPhotos([], diagnostics={"photo_urls": 0, "downloaded_unique": 0})

    async def analyze(
        listing: CarListing,
        client: StructuredClient,
        cache: AnalysisCache | None = None,
    ) -> Never:
        """Имитирует отказ после успешного чтения второй карточки.

        :param listing: Загруженная карточка.
        :param client: Клиент анализа описания.
        :param cache: Кэш анализа или None без кэширования.
        :raises Exception: Заданный для сценария отказ.
        """
        raise failure("личная переписка")

    adapters.analyze = analyze
    adapters.provider = lambda name: ListingProvider(listings, failure)
    adapters.review = review
    with caplog.at_level(logging.INFO, logger="app.services"):
        with pytest.raises(NoPreparedOffer, match="проверенным основным фото"):
            await prepare_offer(
                CarSearchFilters(brand="Audi", model="A8"),
                Settings(enabled_providers="auto_ru"),
                Decimal("0.22"),
                NO_MARKUP,
                adapters=adapters,
            )
    formatter = JsonFormatter("test")
    events = [
        json.loads(formatter.format(record))
        for record in caplog.records
        if getattr(record, "event_fields", {}).get("operation") in {"load_detail", "analyze_detail"}
    ]
    assert {(event["operation"], event["listing_id"]) for event in events} == {
        ("load_detail", "bad-detail"),
        ("analyze_detail", "bad-photo"),
    }
    for event in events:
        assert event["error"] == failure.__name__
        assert bool(event.get("traceback")) == (failure is KeyError)
        assert "личная переписка" not in str(event)
    assert "id=bad-photo url=https://example.com/2 rejected: no verified front photo" in caplog.text
    assert "'downloaded_unique': 0" in caplog.text
    assert "listings filtered by the marketplace are not individually visible" in caplog.text
