"""Проверки спроса и общего отбора по трём площадкам без обращения к сети."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from app.core.config import Settings
from app.domain.errors import ListingExcluded
from app.domain.schemas import CarListing
from app.domain.seller_exclusions import SELLER_NAME_FIELD, seller_key
from app.providers.avtonika import AvtonikaProvider
from app.providers.base import ProviderAccessRestricted
from app.ready.avtonika import CatalogSearch
from app.ready.demand import Event, choose
from app.ready.demo import DemoFeed
from app.ready.equipment import retain_equipment
from app.ready.market import CheckedPrice, estimate
from app.ready.marketplaces import Parsers
from app.ready.models import Card, Profile, Source
from app.ready.selection import select_offers
from app.ready.sources import Config


def test_model_ranking_preserves_the_most_frequent_conditions() -> None:
    """Повторные версии в одном письме не вытесняют другую популярную модель."""
    now = datetime.now(UTC)
    mazda = Profile(brand="Mazda", model="CX-5", year_from=2026, cities=("Москва",))
    older = mazda.model_copy(update={"year_from": 2025})
    lexus = Profile(brand="Lexus", model="RX")
    events = [
        Event(id=str(i), channel="mail", occurred=now, success=False, items=items)
        for i, items in enumerate([[mazda], [mazda], [older], [older, mazda], [lexus], [lexus]])
    ]
    assert choose(events, now.date(), [], 2) == [
        mazda,
        lexus.model_copy(update={"year_from": now.year}),
    ]


def test_price_comparison_excludes_self_duplicates_and_incompatible_cars() -> None:
    """Медиана требует три других машины и учитывает только одну цену каждого аналога."""
    card = Card(
        brand="Mazda",
        model="CX-5",
        year=2026,
        mileage=20,
        power_hp=Decimal(155),
        currency="RUB",
        country="RU",
        external_id="1",
        url="https://example.org/car",
        observed=datetime.now(UTC),
    )
    target = CheckedPrice("target", card, Decimal(80))
    candidates = [
        target,
        CheckedPrice("target", card, Decimal(75)),
        CheckedPrice("one", card, Decimal(90)),
        CheckedPrice("two", card, Decimal(120)),
        CheckedPrice("two", card, Decimal(100)),
        CheckedPrice("older", card.model_copy(update={"year": 2025}), Decimal(70)),
        CheckedPrice("used", card.model_copy(update={"mileage": 1021}), Decimal(70)),
        CheckedPrice("other", card.model_copy(update={"power_hp": Decimal(192)}), Decimal(140)),
    ]
    sparse = estimate(1, 1, Decimal(95), target, candidates)
    assert sparse.sample == 2 and sparse.median_rub is None and sparse.difference_pct is None
    candidates.append(CheckedPrice("three", card, Decimal(130)))
    price = estimate(1, 1, Decimal(95), target, candidates)
    assert price.sample == price.assumed_vat == 3
    assert price.median_rub == 100 and price.difference_pct == -5


def test_previous_equipment_never_restores_availability_or_another_trim() -> None:
    """Обновление не возвращает старую цену, наличие или опции другой версии."""
    now = datetime.now(UTC)
    feed = DemoFeed(now)
    old = feed.card("one", 100, "Москва")
    fresh = feed.card(
        "one",
        200,
        "Москва",
        observed=now,
        trim=None,
        equipment=["Массаж"],
        in_stock=False,
    )
    merged = retain_equipment(old, fresh)
    assert merged.price == 200 and merged.in_stock is False
    assert merged.trim == old.trim and merged.equipment == ["Массаж", *old.equipment]
    for changed in ({"trim": "Luxury"}, {"vin": "WDD22300000000001"}, {"seller": "Другой"}):
        assert retain_equipment(old, fresh.model_copy(update=changed)).equipment == ["Массаж"]


async def test_catalog_verifies_original_urls_before_joint_ranking(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Убирает проданные и неподходящие машины, обновляет цены, берёт резерв со второй страницы."""
    monkeypatch.setenv("READY_AVTONIKA_SOURCES", "auto.ru,drom.ru,avito.ru")
    monkeypatch.setenv("LEASING_MARKUP_RUB", "100")
    monkeypatch.chdir(tmp_path)
    config = Config(root=tmp_path).model_copy(update={"interval": 0})
    now = datetime.now(UTC)
    terms = config.terms(now)
    profile = Profile(brand="Mazda", model="CX-5", year_from=2025, excluded_cities=("Казань",))
    urls = {
        "auto.ru": "https://auto.ru/cars/used/sale/mazda/cx_5/1160908875-599c34e3/",
        "drom.ru": "https://auto.drom.ru/moscow/mazda/cx-5/12345678.html",
        "avito.ru": "https://www.avito.ru/moskva/avtomobili/mazda_cx-5_2026_8527891831",
    }

    async def page(path: str, params: dict[str, str | int]) -> dict[str, object]:
        """Возвращает срез агрегатора, в котором самые дешёвые объявления уже устарели."""
        domain = str(params["source"])
        url = urls[domain]
        base = dict(
            marka="Mazda",
            model="CX-5",
            dt=(now - timedelta(days=20)).isoformat(),
            year=2026,
            run=70,
            onorder=0,
            damaged=0,
            region="Московская область",
        )
        if domain != "avito.ru":
            return {"count": 1, "ads": [dict(base, id="a", url=url, price=500)]}
        ids = range(1, 8) if not params["offset"] else range(8, 10)
        return {
            "count": 9,
            "ads": [dict(base, id=str(i), url=url[:-1] + str(i), price=i * 100) for i in ids],
        }

    first_read = True
    options = [f"Опция {i}" for i in range(90)] + ["Сиденья с массажем", "Вентиляция сидений"]

    async def detail(url: str) -> CarListing:
        """Имитирует изменения на площадках после выгрузки."""
        nonlocal first_read
        source = "auto_ru" if "auto.ru" in url else "drom" if "drom.ru" in url else "avito"
        initial = source == "auto_ru" and first_read
        if initial:
            first_read = False
        i = int(url[-1]) if source == "avito" else 0
        if i == 1:
            raise ListingExcluded("Объявление закрыто")
        return CarListing(
            brand="Mazda",
            model="cx_5" if source == "auto_ru" else "CX-5",
            source=source,
            source_url=url,
            external_id="native",
            price=Decimal({"auto_ru": 850 if initial else 900, "drom": 600}.get(source, i * 100)),
            currency="RUB",
            country="RU",
            year=2024 if i == 2 else 2026,
            mileage_km=1500 if i == 3 else 70,
            city={4: "Грозный", 5: "Казань"}.get(i, "Москва"),
            published_at=now - timedelta(days=31) if i == 6 else None,
            extra={
                SELLER_NAME_FIELD: "Исключён" if i == 7 else "Дилер",
                "engine_volume_display": "2,0 л" if source == "auto_ru" else "",
                "catalog_equipment": [*options] if initial else [],
            },
            description_original="В наличии. Растаможен. Цена с НДС.",
        )

    def factory(source: Source) -> CatalogSearch:
        """Создаёт провайдера с локальными ответами выдачи и карточек."""
        api = AvtonikaProvider()
        monkeypatch.setattr(api, "_get", page)
        return CatalogSearch(source, api, detail, 0)

    parsers = Parsers(config, Settings(), factory, lambda: datetime.now(UTC))
    excluded = {seller_key("Исключён")}
    pages = [await parsers.read(s, profile, "", terms, excluded) for s in terms.sources]
    result = select_offers(pages, profile, terms, excluded, datetime.now(UTC))
    assert [(p.source, p.total) for p in result.available] == [
        ("drom", Decimal(700)),
        ("avito", Decimal(900)),
        ("auto_ru", Decimal(1000)),
        ("avito", Decimal(1000)),
    ]
    assert result.available[1].card.city == "Москва"
    assert result.available[2].candidate.listing.model == "CX-5"
    assert result.available[2].candidate.listing.engine_volume_cm3 == 2000
    assert result.available[2].candidate.listing.equipment == options


async def test_auto_ru_coupe_requires_explicit_body(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """В общей выдаче Cayenne учитывает только явное купе и пробег из Автоники."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("READY_AVTONIKA_SOURCES", "auto.ru")
    monkeypatch.setenv("LEASING_MARKUP_RUB", "100")
    config = Config(root=tmp_path).model_copy(update={"interval": 0})
    now = datetime.now(UTC)
    profile = Profile(brand="Porsche", model="Cayenne Coupe", year_from=2026)
    api = AvtonikaProvider()

    async def page(path: str, params: dict[str, str | int]) -> dict[str, object]:
        """Отдаёт оба кузова по общему запросу."""
        if params["model"] != "Cayenne":
            return {"count": 0, "ads": []}
        return {
            "count": 2,
            "ads": [
                {
                    "id": str(i),
                    "url": f"https://auto.ru/cars/used/sale/porsche/cayenne/116090887{i}-599c34e3/",
                    "marka": "Porsche",
                    "model": "Cayenne",
                    "body": body,
                    "enginevolLiters": 3,
                    "price": 10000000 + i,
                    "dt": now.isoformat(),
                    "year": 2026,
                    "run": 15,
                    "onorder": 0,
                    "damaged": 0,
                }
                for i, body in enumerate(("Внедорожник 5 дв.", "Внедорожник 5 дв. Coupé"))
            ],
        }

    async def detail(url: str) -> CarListing:
        """Открывает карточку площадки с общим именем семейства."""
        return CarListing(
            brand="Porsche",
            model="cayenne",
            source="auto_ru",
            source_url=url,
            external_id="native",
            price=Decimal(10500000),
            currency="RUB",
            country="RU",
            year=2026,
            city="Москва",
            extra={SELLER_NAME_FIELD: "Дилер", "attributes": {"Привод": "full"}},
            description_original="В наличии",
        )

    monkeypatch.setattr(api, "_get", page)
    provider = CatalogSearch("auto_ru", api, detail, 0)
    parsers = Parsers(config, Settings(), lambda _: provider, lambda: datetime.now(UTC))
    terms = config.terms(now)
    batch = await parsers.read("auto_ru", profile, "", terms, set())
    result = select_offers([batch], profile, terms, set(), datetime.now(UTC))
    assert [(p.listing, p.card.mileage) for p in result.available] == [("auto_ru:1", 15)]
    listing = result.available[0].candidate.listing
    assert listing.engine_volume_cm3 == 3000
    assert listing.extra["attributes"] == {"Привод": "Полный", "Цвет салона": None}


@pytest.mark.parametrize("paused", [False, True])
async def test_avito_throttle_checks_avtonika_and_adds_unspecified_vat(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    paused: bool,
) -> None:
    """Сохраняет перепроверку через API, исключает снятые и нерастаможенные машины."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("READY_AVTONIKA_SOURCES", "avito.ru")
    monkeypatch.setenv("LEASING_MARKUP_RUB", "200000")
    monkeypatch.setenv("LEASING_VAT_RATE", "0.22")
    monkeypatch.setenv("READY_REQUIRE_CUSTOMS", "false")
    config = Config(root=tmp_path).model_copy(update={"interval": 0})
    now = datetime.now(UTC)
    terms = config.terms(now)
    profile = Profile(brand="Mazda", model="CX-5", cities=("Самара",))
    api = AvtonikaProvider()
    blocked = paused

    async def direct(url: str) -> CarListing:
        """Не позволяет повторно открывать площадку до конца паузы."""
        nonlocal blocked
        if blocked:
            pytest.fail("Повторный запрос к ограничившему доступ Авито")
        blocked = True
        raise ProviderAccessRestricted(status_code=429, retry_after="1800")

    async def response(path: str, params: dict[str, str | int]) -> dict[str, object]:
        """Отдаёт четыре объявления с разными результатами проверки активности."""
        if path == "/searchAds":
            return {
                "count": 4,
                "ads": [
                    {
                        "id": str(i),
                        "url": f"https://www.avito.ru/samara/avtomobili/mazda_cx-5_852789183{i}",
                        "marka": "Mazda",
                        "model": "CX-5",
                        "dt": now.isoformat(),
                        "year": 2026,
                        "run": 5,
                        "price": 3000000 + i,
                        "region": "Самарская область",
                        "address": "Самарская обл., Самара",
                        "complect": "{Комплектация:Base,Обмен:Возможен}",
                        "damaged": 0,
                        "onorder": 0,
                        "company": True,
                        "fio": "Дилер",
                    }
                    for i in range(4)
                ],
            }
        identifier = params["id"]
        return {
            "status": "removed" if identifier == "0" else "alive",
            "checkedAt": (now - timedelta(hours=1) if identifier == "1" else now).isoformat(),
            "info": "В наличии. Не растаможен." if identifier == "2" else "В наличии.",
            "price": 3300000,
        }

    monkeypatch.setattr(api, "_get", response)
    provider = CatalogSearch("avito", api, direct, 0)
    parsers = Parsers(config, Settings(), lambda _: provider, lambda: datetime.now(UTC))
    page = await parsers.read("avito", profile, "самара", terms, set(), avito_paused=paused)
    result = select_offers([page], profile, terms, set(), datetime.now(UTC))
    assert [(p.listing, p.total) for p in result.available] == [("avito:3", Decimal(4270000))]
    assert result.available[0].card.trim == "Base"
    assert page.pause is not None or paused
    strict = terms.model_copy(update={"require_customs": True})
    assert not select_offers([page], profile, strict, set(), datetime.now(UTC)).available
    required = profile.model_copy(update={"vat_required": True})
    assert not select_offers([page], required, terms, set(), datetime.now(UTC)).available
