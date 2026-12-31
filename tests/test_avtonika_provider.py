"""Проверяет отбор и повторную проверку объявлений Авито через Автонику."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from app.documents.offer import proposal_features
from app.domain.errors import InvalidListing
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.seller_type import SellerType, seller_type
from app.offers.cards.collection import CardCollection
from app.offers.diagnostics.report import OfferDiagnostics
from app.offers.selection.eligibility import listing_rejections
from app.providers.avtonika import AvtonikaProvider
from app.providers.base import ProviderUnavailable
from app.providers.registry import detail_batch
from app.services.listing_details import load_detail
from pydantic import JsonValue


def ad(identifier: str, price: int, **updates: JsonValue) -> dict[str, JsonValue]:
    """Создаёт карточку с действительной датой и минимальными характеристиками.

    :param identifier: Идентификатор объявления.
    :param price: Цена в рублях.
    :param updates: Переопределения полей карточки.
    :returns: Данные в формате Автоники.
    """
    return {
        "id": identifier,
        "marka": "Mitsubishi",
        "model": "L200",
        "price": price,
        "url": "https://www.avito.ru/moskva/avtomobili/mitsubishi_l200_2026_8527891831",
        "dt": datetime.now(UTC).isoformat(),
        "year": 2026,
        "run": 30,
        "horse": 184,
        "damaged": 0,
        "onorder": 0,
        **updates,
    }


async def test_search_selects_fresh_lowest_price_without_orders_or_damage() -> None:
    """Отбрасывает старые и заказные машины до сортировки по цене."""
    provider = AvtonikaProvider()
    provider._get = AsyncMock(
        return_value={
            "count": 5,
            "ads": [
                ad("a", 500, company=True),
                ad("b", 300, company=False),
                ad("c", 100, onorder=1),
                ad("d", 50, damaged=1),
                ad("e", 10, dt=(datetime.now(UTC) - timedelta(days=20)).isoformat()),
            ],
        }
    )
    filters = CarSearchFilters(
        brand="Mitsubishi",
        model="L200",
        search_recent_days=14,
        search_in_stock=True,
        search_no_damage=True,
    )
    cars = await provider.search(filters)
    assert [car.price for car in cars] == [300, 500]
    assert [seller_type(car) for car in cars] == [SellerType.INDIVIDUAL, SellerType.BUSINESS]
    params = provider._get.await_args.args[1]
    assert params["source"] == "avito.ru" and params["sort"] == "time_desc"


@pytest.mark.parametrize(
    ("model", "catalog_model"),
    [("GLE Coupe", "GLE-класс Coupe"), ("GLC Coupe", "GLC-класс Coupe")],
)
async def test_mercedes_coupe_search_uses_avtonika_catalog(model: str, catalog_model: str) -> None:
    """Запрашивает точное имя купе в Автонике и не смешивает GLE с GLC."""
    provider = AvtonikaProvider()
    provider._get = AsyncMock(
        return_value={
            "count": 2,
            "ads": [
                ad("gle", 10_900_000, marka="Mercedes-Benz", model="GLE-класс Coupe"),
                ad("glc", 8_600_000, marka="Mercedes-Benz", model="GLC-класс Coupe"),
            ],
        },
    )
    cars = await provider.search(CarSearchFilters(brand="Mercedes-Benz", model=model))
    assert provider._get.await_args.args[1]["model"] == catalog_model
    assert [car.model for car in cars] == [catalog_model]


async def test_price_search_reads_past_unsuitable_first_hundred() -> None:
    """Находит дешёвые машины за сотней заказных и не считает дубли дважды."""

    def respond(request: httpx.Request) -> httpx.Response:
        """Возвращает страницу отсортированной выдачи.

        :param request: Запрос поиска с начальным смещением.
        :returns: Страница объявлений с общим числом результатов.
        """
        assert request.url.params["sort"] == "price_asc"
        pages = {
            0: [ad(str(i), i + 1, onorder=1) for i in range(60)],
            60: [ad(str(i), i + 1, damaged=1) for i in range(60, 119)] + [ad("119", 120)],
            120: [ad("119", 120), ad("120", 121)],
        }
        ads = pages[int(request.url.params["offset"])]
        return httpx.Response(200, json={"count": 122, "ads": ads})

    filters = CarSearchFilters(
        limit=2,
        sort_by_price=True,
        search_no_damage=True,
        search_in_stock=True,
    )
    async with httpx.AsyncClient(
        base_url="https://avtonika.invalid",
        transport=httpx.MockTransport(respond),
    ) as client:
        cars = await AvtonikaProvider(client=client).search(filters)
    assert [car.price for car in cars] == [120, 121]


async def test_district_applies_before_price_limit() -> None:
    """Не отдаёт места в ценовой выборке машинам вне запрошенного округа."""
    provider = AvtonikaProvider()
    provider._get = AsyncMock(
        return_value={
            "count": 5,
            "ads": [
                ad("a", 100, region="Самарская область"),
                ad("b", 200, region="Киров"),
                ad("c", 300, region="Московская область"),
                ad("d", 400, region="Химки"),
                ad("e", 500, region="Калужская обл., г. Киров"),
            ],
        },
    )
    filters = CarSearchFilters(city="Центральный федеральный округ", sort_by_price=True, limit=3)
    assert [car.external_id for car in await provider.search(filters)] == ["c", "d", "e"]


async def test_avtonika_keeps_later_candidates_for_offer_batches() -> None:
    """Карточки после первых двадцати доступны для проверки цены КП и ссылок из письма."""
    provider = AvtonikaProvider()
    provider._get = AsyncMock(
        return_value={"count": 24, "ads": [ad(str(i), 500 + i) for i in range(24)]},
    )
    cars = await provider.search(CarSearchFilters(limit=22))
    assert [car.external_id for car in cars] == [str(i) for i in range(22)]


@pytest.mark.parametrize(
    ("status", "description", "accepted"),
    [
        ("alive", "Автомобиль в наличии", True),
        ("removed", "Автомобиль в наличии", False),
        ("alive", "Под заказ, ранее был в наличии", False),
        ("alive", "Не в наличии", False),
        ("alive", "Автомобиль", True),
        ("alive", "Машина находится на нашей площадке", True),
        ("alive", "Автомобиль на складе в Москве", True),
        ("alive", "Авто уже в нашем автосалоне", True),
        ("alive", "Готов к выдаче сегодня", True),
        ("alive", "Не готов к выдаче", False),
        ("alive", "Будет готов к выдаче через месяц", False),
        ("alive", "В наличии — нет", False),
        ("alive", "Автомобиль на складе в Китае", False),
        ("alive", "Новый автомобиль. Запчасти на складе", True),
        ("alive", "В наличии нет, привезём", False),
        ("alive", "В наличии, но в резерве", False),
        ("alive", "Готов к выдаче, пока в пути", False),
        ("alive", "Готов к выдаче под-заказ", False),
        ("alive", "Авто на нашей площадке, продано", False),
    ],
)
async def test_detail_requires_active_ad_and_confirmed_stock(
    status: str,
    description: str,
    accepted: bool,
) -> None:
    """Принимает отметку наличия при активной карточке без противоречий в описании."""
    provider = AvtonikaProvider()
    provider._get = AsyncMock(
        side_effect=[
            {"count": 1, "ads": [ad("a", 500)]},
            {
                "status": status,
                "price": 450,
                "info": description,
                "checkedAt": datetime.now(UTC).isoformat(),
            },
        ]
    )
    cars = await provider.search(CarSearchFilters(search_in_stock=True))
    if accepted:
        result = await provider.get_listing(cars[0].external_id)
        assert result.price == 450 and result.description_original == description
    else:
        with pytest.raises(InvalidListing):
            await provider.get_listing(cars[0].external_id)


async def test_old_check_cannot_confirm_availability() -> None:
    """Не принимает устаревшую проверку активного объявления за свежую."""
    provider = AvtonikaProvider()
    provider._get = AsyncMock(
        side_effect=[
            {"count": 1, "ads": [ad("a", 500)]},
            {
                "status": "alive",
                "price": 500,
                "info": "В наличии",
                "checkedAt": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
            },
        ]
    )
    cars = await provider.search(CarSearchFilters(search_in_stock=True))
    with pytest.raises(ProviderUnavailable):
        await provider.get_listing(cars[0].external_id)


async def test_missing_lm_badge_is_verified_on_avito() -> None:
    """Восстанавливает модификацию из оригинала, когда в выдаче есть только семейство."""
    url = "https://www.avito.ru/kudrovo/avtomobili/lexus_lm_2.5_cvt_2026_10_km_8456304193"
    original = CarListing(
        source="avito",
        external_id="8456304193",
        source_url=url,
        brand="Lexus",
        model="LM",
        title="Lexus LM 2.5 CVT, 2026",
        price=17_400_000,
        currency="RUB",
        country="RU",
        extra={"attributes": {"Модификация": "LM 350h 2.5 4WD CVT (250 л.с.)"}},
    )
    provider = AvtonikaProvider(AsyncMock(return_value=original))
    summary = ad("a", 17_400_000, marka="Lexus", model="LM", url=url, modification=None)
    provider._get = AsyncMock(
        side_effect=[
            {"count": 1, "ads": [summary]},
            {
                "status": "alive",
                "price": 17_400_000,
                "info": "Автомобиль в наличии",
                "checkedAt": datetime.now(UTC).isoformat(),
            },
        ],
    )
    filters = CarSearchFilters(brand="Lexus", model="LM", modification="350h", year_from=2026)
    cars = await provider.search(filters)
    detail = await provider.get_listing(cars[0].external_id)
    assert not list(listing_rejections(detail, filters))


async def test_candidates_respect_power_before_sorting() -> None:
    """Не занимает место дешёвым автомобилем с неподходящей мощностью."""
    provider = AvtonikaProvider()
    provider._get = AsyncMock(
        return_value={
            "count": 2,
            "ads": [ad("a", 100, horse=100), ad("b", 200, horse=184)],
        }
    )
    cars = await provider.search(CarSearchFilters(brand="Mitsubishi", model="L200", power_hp=184))
    assert [car.price for car in cars] == [200]


@pytest.mark.parametrize(
    ("company", "name", "expected"),
    [
        (None, 'ООО «Авто»', SellerType.BUSINESS),
        (False, 'ООО «Авто»', SellerType.UNKNOWN),
        (None, "Андрей", None),
        (False, "Андрей", SellerType.INDIVIDUAL),
    ],
)
async def test_seller_after_avtonika_refresh(
    company: bool | None,
    name: str,
    expected: SellerType | None,
) -> None:
    """Сверяет флаг компании с правовой формой и не переносит имя частника в карточку."""
    provider = AvtonikaProvider()
    summary = ad("a", 500, company=company, fio=name, isLikelyReseller=True)
    provider._get = AsyncMock(
        side_effect=[
            {"count": 1, "ads": [summary]},
            {"status": "alive", "price": 500, "checkedAt": datetime.now(UTC).isoformat()},
        ],
    )
    (car,) = await provider.search(CarSearchFilters())
    detail = await provider.get_listing(car.external_id)
    assert seller_type(car) == seller_type(detail) == expected
    assert "Андрей" not in detail.model_dump_json()


async def test_live_description_supplies_offer_features() -> None:
    """Извлекает оснащение из обновлённого описания без заголовка и маркеров."""
    provider = AvtonikaProvider()
    description = (
        "Автомобиль в наличии!\u2028V-Series\u2028Панорамная крыша Power SkyGlass"
        "\u2028Камера заднего вида с омывателем\u2028Подогрев сидений отсутствует"
        "\u2028За доплату:\u2028Адаптивные фары\u2028Лизинг с НДС и без НДС"
    )
    provider._get = AsyncMock(side_effect=[
        {"count": 1, "ads": [ad("a", 500)]},
        {"status": "alive", "price": 500, "info": description,
         "checkedAt": datetime.now(UTC).isoformat()},
    ])
    cars = await provider.search(CarSearchFilters(search_in_stock=True))
    listing = await provider.get_listing(cars[0].external_id)
    assert set(proposal_features(listing)) == {
        "Панорамная крыша Power SkyGlass", "Камера заднего вида с омывателем",
    }


async def test_closed_and_order_only_are_not_loading_errors() -> None:
    """Сохраняет обе причины в отчёте и разрешает следующую попытку при пустом отборе."""
    provider = AvtonikaProvider()
    provider._get = AsyncMock(
        side_effect=[
            {"count": 2, "ads": [ad("a", 4990000), ad("b", 5750000)]},
            {"status": "removed"},
            {
                "status": "alive",
                "price": 5750000,
                "info": "Автомобиль поставляется ПОД ЗАКАЗ из ОАЭ.",
                "checkedAt": datetime.now(UTC).isoformat(),
            },
        ],
    )
    filters = CarSearchFilters(search_in_stock=True)
    results = (provider, await provider.search(filters))
    cards = CardCollection(load_detail, detail_batch)
    diagnostics = OfferDiagnostics()
    batch = await cards.fetch(
        provider.name, results, diagnostics, asyncio.Semaphore(2),
    )
    cards.merge({provider.name: results}, {provider.name: batch})
    assert not cards.details
    summary = diagnostics.summary()
    assert "Объявление закрыто на Авито" in summary
    assert "поставка под заказ" in summary
    assert "Не удалось загрузить" not in summary
