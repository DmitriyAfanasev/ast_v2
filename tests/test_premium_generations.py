"""Проверки поиска премиальных моделей и поколений в каталогах обеих площадок."""

import json
from decimal import Decimal
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from app.catalog.auto_ru_catalog import AUTO_RU_MODELS
from app.catalog.model_identity import resolve_catalog_model
from app.core.config import Settings
from app.domain.generation_catalog import model_generations
from app.domain.mail_thread import EmailSearchRequest
from app.domain.schemas import CarListing, CarSearchFilters
from app.offers.cards.rules import rejection_reasons
from app.offers.search.attempts import offer_search_attempts
from app.offers.search.filters import marketplace_filters
from app.offers.selection.ranking import score_listing
from app.parsers.auto_ru import parse_auto_ru_html
from app.providers.auto_ru import AutoRuProvider
from app.providers.avito_catalog import avito_search_text
from app.providers.base import matches
from app.providers.drom import DromProvider
from app.providers.model_routes import auto_ru_generation_paths, catalog_search_path
from app.services import offer_workflow as workflow
from pydantic import JsonValue


@pytest.mark.parametrize(
    ("name", "auto", "drom"),
    [
        ("Jaguar F-Pace", "jaguar/f_pace", "jaguar/f-pace"),
        ("Хончи E-HS9", "hongqi/e_hs9", "hongqi/e-hs9"),
        ("Мазерати Леванте", "maserati/levante", "maserati/levante"),
        ("Ламборгини Урус", "lamborghini/urus", "lamborghini/urus"),
        ("Аватр 12", "avatr/12", "avatr/12"),
        ("Lynk & Co 900", "lynk_co/900", "lynk_and_co/900"),
        ("MB 190 (W201)", "mercedes/w201", "mercedes-benz/190"),
        ("МБ Ванео", "mercedes/vaneo", "mercedes-benz/vaneo"),
        ("Мерс ЦЛК", "mercedes/clk_klasse", "mercedes-benz/clk-class"),
        ("МБ ГЛЕ 167", "mercedes/gle_klasse/25021776", "mercedes-benz/gle-class/generation2"),
        ("MB GLE167", "mercedes/gle_klasse/25021776", "mercedes-benz/gle-class/generation2"),
        (
            "Mercedes - Benz ГЛС 167",
            "mercedes/gls_klasse/25021753",
            "mercedes-benz/gls-class/generation2",
        ),
        (
            "Мерс ГЛЕ Купе 167",
            "mercedes/gle_klasse_coupe/25023238",
            "mercedes-benz/gle_coupe/generation2",
        ),
        ("МБ ГЛЦ Купе 254", "mercedes/glc_coupe/23556639", "mercedes-benz/glc_coupe/generation2"),
        ("Мерседес Гелик 465", "mercedes/g_klasse/23919023", "mercedes-benz/g-class/generation3"),
        ("Мерседес E-Класс 214", "mercedes/e_klasse/23584850", "mercedes-benz/e-class/generation6"),
        ("МБ V-Класс 447", "mercedes/v_klasse/23963589", "mercedes-benz/v-class/generation3"),
        ("Toyota LC300", "toyota/land_cruiser", "toyota/land_cruiser"),
        ("Toyota RAV4 VI (XA60)", "toyota/rav_4/24084866", "toyota/rav4/generation6"),
        ("Мерседес Майбах GLS", "mercedes/maybach_gls", "mercedes-benz/gls-class"),
        ("Voyah Free+", "voyah/free/24088497", "voyah/free_plus"),
        ("БМВ Х5 G05", "bmw/x5/23510867", "bmw/x5/generation4"),
        ("BMW X5 IV (G05)", "bmw/x5/23510867", "bmw/x5/generation4"),
        (
            "Mercedes-Benz GLE Coupe C167",
            "mercedes/gle_klasse_coupe/25023238",
            "mercedes-benz/gle_coupe/generation2",
        ),
        (
            "Land Rover Range Rover L460",
            "land_rover/range_rover/23093220",
            "land_rover/range_rover/generation5",
        ),
        ("Lexus LX 600 J300", "lexus/lx/23104400", "lexus/lx600/generation4"),
        ("Porsche Cayenne E3", "porsche/cayenne/23578144", "porsche/cayenne/generation3"),
    ],
)
def test_premium_routes(name: str, auto: str, drom: str) -> None:
    """Сверяет независимые пути для одной заявки, включая индексы и составные имена."""
    filters = CarSearchFilters(brand=name)
    assert catalog_search_path(filters, "auto_ru") == auto
    assert catalog_search_path(filters, "drom") == drom


def test_catalog_generations() -> None:
    """Проверяет распознавание всех собранных кодов и порядок выпусков внутри поколения."""
    checked: set[int] = set()
    for brand, model in AUTO_RU_MODELS:
        for entry in model_generations(brand, model):
            if entry.auto_ru_ids[0] in checked:
                continue
            checked.add(entry.auto_ru_ids[0])
            for marker in (*entry.codes, f"{entry.number}-е поколение"):
                filters = CarSearchFilters(brand=brand, model=f"{model} {marker}")
                assert resolve_catalog_model(filters).generation == entry, filters
                paths = auto_ru_generation_paths(filters)
                assert [int(path.split("/")[-1]) for path in paths] == list(
                    reversed(entry.auto_ru_ids),
                )
    assert len(checked) >= 124


def test_restyling_routes() -> None:
    """Ограничивает выдачу конкретным рестайлингом или всеми обновлёнными выпусками."""
    filters = CarSearchFilters(brand="Audi", model="Q7", modification="4M", restyling=2)
    assert auto_ru_generation_paths(filters) == ("audi/q7/23883368",)
    assert catalog_search_path(filters, "drom") == "audi/q7/generation2"
    assert resolve_catalog_model(filters).modification is None
    any_update = CarSearchFilters(brand="Audi Q7 4M рестайлинг")
    assert auto_ru_generation_paths(any_update) == ("audi/q7/23883368", "audi/q7/21646875")


@pytest.mark.parametrize("text", ["не G05", "F15 или G05", "желательно G05", "2024 год", "G06"])
def test_no_generation_guess(text: str) -> None:
    """Не сужает поиск по году, чужому коду или неоднозначной заявке."""
    filters = CarSearchFilters(brand="BMW X5", search_request=text)
    assert catalog_search_path(filters, "auto_ru") == "bmw/x5"
    assert catalog_search_path(filters, "drom") == "bmw/x5"


@pytest.mark.parametrize(
    ("name", "text", "path"),
    [
        ("Mercedes-Benz GLS", "Нужен Майбах GLS 600", "mercedes/maybach_gls"),
        ("Mercedes-Benz GLE", "GLE купе C167", "mercedes/gle_klasse_coupe/25023238"),
        ("Mercedes-Benz GLE", "GLE Coupe C167", "mercedes/gle_klasse_coupe/25023238"),
        (
            "Land Rover Range Rover",
            "Рендж Ровер Спорт L461",
            "land_rover/range_rover_sport/23275510",
        ),
        ("Voyah Free", "Нужен Voyah Free+", "voyah/free/24088497"),
        ("Toyota RAV4", "RAV4 Luxury Edition 2.0 CVT AWD XA60", "toyota/rav_4/24084866"),
    ],
)
def test_generation_after_variant(name: str, text: str, path: str) -> None:
    """Использует выпуски выбранной версии, даже когда из письма извлекли только семейство."""
    filters = CarSearchFilters(brand=name, search_request=text)
    assert catalog_search_path(filters, "auto_ru") == path


async def test_old_generation_from_email(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сохраняет старое поколение при поиске мотора и объявлений без ограничения текущим годом."""
    client = AsyncMock()
    client.complete.return_value = json.dumps({"brand": "BMW", "model": "X5"})
    engine = AsyncMock(return_value=None)
    monkeypatch.setattr(workflow, "offer_client", lambda *args, **kwargs: client)
    monkeypatch.setattr(workflow, "lookup_engine", engine)
    filters = await workflow.request_extractor(Settings()).filters("Подберите BMW X5 F15")
    assert filters.year_from is None and filters.generation is not None
    assert engine.await_args is not None
    assert engine.await_args.args[0].generation == filters.generation
    assert "generation" not in filters.model_dump()
    search = marketplace_filters(filters)
    assert catalog_search_path(search, "auto_ru") == "bmw/x5/10382710"
    assert catalog_search_path(search, "drom") == "bmw/x5/generation3"


@pytest.mark.parametrize("cached", [False, True])
async def test_rav4_xa60_from_forwarded_mail(monkeypatch: pytest.MonkeyPatch, cached: bool) -> None:
    """Находит белый RAV4 Luxury в ЦФО и проверяет индекс по поколению карточки."""
    client = AsyncMock()
    client.complete.return_value = json.dumps(
        {
            "brand": "Toyota",
            "model": "RAV4 XA60",
            "modification": "2.0",
            "nominal_engine_volume_cm3": 2000,
            "trim": "Luxury Edition",
            "transmission": "cvt",
            "drive": "full",
            "budget_rub": 5400000,
        },
    )
    monkeypatch.setattr(workflow, "offer_client", lambda *args, **kwargs: client)
    monkeypatch.setattr(workflow, "lookup_engine", AsyncMock(return_value=None))
    message = EmailSearchRequest(
        "FW: Toyota RAV4 Luxury Edition 2.0 CVT AWD XA60 БЕЛЫЙ цвет",
        "> Смотрит Toyota RAV4 Luxury Edition 2.0 CVT AWD XA60 белый цвет кузова\n"
        "> Цена нужна ниже 5,4 млн.\n> ЦФО территориально",
    )
    settings = Settings()
    cache = AsyncMock() if cached else None
    if cache is not None:
        cache.get.return_value = client.complete.return_value.encode()
        client.complete.side_effect = AssertionError("Ожидался разбор из кэша")
    (request,) = await workflow.request_extractor(settings, cache).many(message)
    assert request is not None
    filters = await workflow.request_extractor(settings).filters(request)
    attempts = list(offer_search_attempts(filters))
    assert all(item.city == "ЦФО" and item.body_code == "XA60" for item in attempts)
    search = marketplace_filters(attempts[0])
    assert search.model == "RAV4" and search.search_colors == ["white"]
    assert catalog_search_path(search, "auto_ru") == "toyota/rav_4/24084866"
    assert catalog_search_path(search, "drom") == "toyota/rav4/generation6"
    attrs: dict[str, JsonValue] = {
        "Поколение": "6 поколение",
        "Привод": "4WD",
        "Комплектация": "2.0 CVT 4WD Luxury",
    }
    car = CarListing(
        source="drom",
        external_id="123456789",
        brand="Toyota",
        model="RAV4",
        year=2026,
        transmission="cvt",
        engine_volume_cm3=1987,
        mileage_km=15,
        city="Москва",
        price=Decimal(4150000),
        currency="RUB",
        country="RU",
        color="white",
        extra={"attributes": attrs},
    )
    assert matches(car, search, allow_missing=True)
    assert score_listing(car, filters) is not None
    auto_ru = car.model_copy(
        update={
            "source": "auto_ru",
            "title": "Toyota RAV4 VI (XA60)",
            "extra": {"attributes": {"Привод": "Полный", "Комплектация": "Luxury"}},
        },
    )
    assert score_listing(auto_ru, filters) is not None
    assert score_listing(car.model_copy(update={"engine_volume_cm3": 2487}), filters) is None
    assert score_listing(car.model_copy(update={"city": "Воронеж"}), filters) is not None
    assert score_listing(car.model_copy(update={"city": "Казань"}), filters) is None
    older = resolve_catalog_model(CarSearchFilters(brand="Toyota RAV4 XA50", trim="Luxury Edition"))
    previous = car.model_copy(update={"extra": {"attributes": attrs | {"Поколение": "XA50"}}})
    assert score_listing(previous, older) is None
    for changes in (
        {"Поколение": "5 поколение (XA50)"},
        {"Поколение": ""},
        {"Комплектация": "Luxury Plus"},
        {"Комплектация": "Comfort"},
        {"Привод": "Передний"},
    ):
        other = car.model_copy(update={"extra": {"attributes": attrs | changes}})
        assert score_listing(other, filters) is None


def _listing(title: str) -> CarListing:
    """Создаёт карточку с общим адресом модели и указанным заголовком."""
    return CarListing(
        source="auto_ru",
        external_id="1",
        brand="BMW",
        model="x5",
        title=title,
        city="Москва",
        price=Decimal(5000000),
        currency="RUB",
        country="RU",
    )


@pytest.mark.parametrize(
    ("model", "modification", "text"),
    [
        ("S-Class Long 223", None, ""),
        ("S-Класс Long", None, "Mercedes - Benz S -Класс Long 223 > дизель"),
        ("S-Класс", None, "S-Класс Лонг 223"),
        ("S-Class", "Long 223", ""),
        ("S-Класс 223 Long", None, ""),
        ("S-Class Long (W223)", None, ""),
        ("S-Class W223", "Long", ""),
    ],
)
def test_s_class_long_routes(model: str, modification: str | None, text: str) -> None:
    """Одинаково обрабатывает составное имя из кэша, письма и отдельной модификации."""
    filters = CarSearchFilters(
        brand="Mercedes-Benz",
        model=model,
        modification=modification,
        search_request=text,
    )
    resolved = resolve_catalog_model(filters)
    assert (resolved.model, resolved.modification, resolved.body_code) == (
        "S-Class",
        "Long",
        "W223",
    )
    search = marketplace_filters(resolved)
    assert auto_ru_generation_paths(search) == (
        "mercedes/s_klasse/24988866",
        "mercedes/s_klasse/22491729",
    )
    assert catalog_search_path(search, "drom") == "mercedes-benz/s-class/generation7"
    assert avito_search_text(search) == "Mercedes-Benz S-Класс W223"


async def test_s_class_long_from_mail(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверяет пригодность реального варианта названия и запреты на всех этапах расширения."""
    client = AsyncMock()
    client.complete.return_value = json.dumps(
        {
            "brand": "Mercedes-Benz",
            "model": "S-Class Long 223",
            "vehicle_condition": "new",
            "fuel_type": "diesel",
            "drive": "full",
            "excluded_interior_colors": ["black"],
        }
    )
    monkeypatch.setattr(workflow, "offer_client", lambda *args, **kwargs: client)
    monkeypatch.setattr(workflow, "lookup_engine", AsyncMock(return_value=None))
    filters = await workflow.request_extractor(Settings(_env_file=None)).filters("Mercedes - Benz S -Класс Long 223 > дизель, полный привод, салон не черный > новый")
    title = "Mercedes-Benz S-Класс 450 d Long 4MATIC VII (W223) Рестайлинг, 2026"
    car = _listing(title).model_copy(
        update={
            "brand": "Mercedes-Benz",
            "model": "s_klasse",
            "fuel_type": "diesel",
            "year": 2026,
            "mileage_km": 10,
            "extra": {"attributes": {"Привод": "Полный"}},
        }
    )
    for attempt in offer_search_attempts(filters):
        assert "black" in attempt.excluded_interior_colors
        assert score_listing(car, attempt) is not None
        assert (
            score_listing(car.model_copy(update={"title": title.replace("450", "350")}), attempt)
            is not None
        )
        for changes in (
            {"title": title.replace("VII (W223)", "VI (W222)")},
            {"title": title.replace("VII (W223)", "")},
            {"title": title.replace("Long", ""), "description_original": "В наличии также Long"},
            {"title": title.replace("Long", "не Long")},
            {"title": title.replace("S-Класс", "Maybach S-Класс")},
            {"model": "e_klasse"},
            {"fuel_type": "petrol"},
            {"extra": {"attributes": {"Привод": "Задний"}}},
        ):
            assert score_listing(car.model_copy(update=changes), attempt) is None, changes


def test_s_class_long_in_listing_model() -> None:
    """Проверяет базу и индекс по полю модели при сокращённом заголовке карточки."""
    filters = CarSearchFilters(brand="Mercedes-Benz S-Class Long 223")
    car = _listing("Mercedes-Benz S-Класс").model_copy(
        update={"brand": "Mercedes-Benz", "model": "S-Class Long W223"},
    )
    assert score_listing(car, filters) is not None
    assert score_listing(car.model_copy(update={"model": "S-Class W223"}), filters) is None
    assert score_listing(car.model_copy(update={"model": "S-Class Long W222"}), filters) is None


def test_s_class_long_keeps_badge_and_does_not_infer_from_power() -> None:
    """Сохраняет отдельный индекс двигателя и не путает мощность с кузовом."""
    filters = CarSearchFilters(
        brand="Mercedes-Benz",
        model="S-Class Long",
        modification="450 d",
        search_request="S-Class Long 223 л.с.",
    )
    result = resolve_catalog_model(filters)
    assert result.generation is None
    assert result.model == "S-Class" and result.modification == "450 d Long"
    assert resolve_catalog_model(result).modification == "450 d Long"


@pytest.mark.parametrize("name", ["MB G63", "МБ Гелик 63", "Мерседес G 63 AMG"])
def test_mercedes_amg_badge(name: str) -> None:
    """Разделяет серию и индекс, сохраняя проверку модификации на обеих площадках."""
    filters = resolve_catalog_model(CarSearchFilters(brand=name))
    assert catalog_search_path(filters, "auto_ru") == "mercedes/g_klasse_amg"
    assert catalog_search_path(filters, "drom") == "mercedes-benz/g-class"
    car = _listing("Mercedes-Benz G63 AMG").model_copy(
        update={"brand": "Mercedes-Benz", "model": "g_klasse_amg"}
    )
    assert score_listing(car, filters) is not None
    assert score_listing(car.model_copy(update={"title": "G 55 AMG"}), filters) is None


def test_mercedes_numeric_body() -> None:
    """Сохраняет точную модель и поколение, отличает индекс мотора от кузова."""
    filters = resolve_catalog_model(CarSearchFilters(brand="МБ ГЛЕ 167"))
    car = _listing("Mercedes-Benz GLE II (V167)").model_copy(
        update={"brand": "Mercedes-Benz", "model": "gle_klasse"}
    )
    assert score_listing(car, filters) is not None
    assert score_listing(car.model_copy(update={"title": "GLE I (W166)"}), filters) is None
    assert score_listing(car.model_copy(update={"model": "gls_klasse"}), filters) is None
    for name in ("GLE 450", "E 300", "GLC 167", "GLE 167 л.с."):
        assert resolve_catalog_model(CarSearchFilters(brand="MB", model=name)).generation is None


def test_lc300_premium_detail() -> None:
    """Проверяет разбор карточки с общим URL и комплектацией только в характеристиках."""
    url = (
        "https://auto.ru/cars/new/group/toyota/land_cruiser/22905534/23504067/1160463945-2c014914/"
    )
    html = """<h1 class="CardHead__title">Toyota Land Cruiser 300 Series, 2026</h1>
      <div class="CardHead__infoItem CardHead__year">Новый</div>
      <div class="PriceUsedOfferNew-x">от 13 890 000 ₽ <div>14 490 000 ₽ без скидок</div></div>
      <li class="CardInfoSummaryComplexRow-x"><div class="CardInfoSummaryComplexRow__cellTitle-x">
      Комплектация</div><div class="CardInfoSummaryComplexRow__cellValue-x"><a>Премиум</a></div></li>
      <li class="CardInfoSummaryComplexRow-x"><div class="CardInfoSummaryComplexRow__cellTitle-x">
      Двигатель</div><div class="CardInfoSummaryComplexRow__cellValue-x">3.4 л, 415 л.с., бензин</div></li>
      <li class="CardInfoSummaryComplexRow-x"><div class="CardInfoSummaryComplexRow__cellTitle-x">
      Привод</div><div class="CardInfoSummaryComplexRow__cellValue-x">Полный</div></li>"""
    filters = resolve_catalog_model(
        CarSearchFilters(
            brand="Toyota",
            model="Land Cruiser",
            trim="премиум",
            fuel_type="petrol",
            drive="full",
            year_from=2026,
            search_request="Срочный поиск Toyota Land Cruiser 300 комплектация премиум. Ближе к Омску!",
        )
    )
    assert filters.model == "Land Cruiser 300" and filters.trim == "премиум"
    (car,) = parse_auto_ru_html(html, page_url=url)
    assert car.price == 14_490_000 and car.extra["equipment_display"] == "Премиум"
    assert matches(car, marketplace_filters(filters), allow_missing=True)
    assert score_listing(car, filters) is not None
    assert not rejection_reasons(car, filters)
    (wrong,) = parse_auto_ru_html(html.replace("Премиум", "Комфорт"), page_url=url)
    assert score_listing(wrong, filters) is None
    for attempt in offer_search_attempts(filters):
        assert attempt.model == "Land Cruiser 300"
        other = car.model_copy(update={"title": "Toyota Land Cruiser 79 70 Series", "extra": {}})
        assert score_listing(other, attempt) is None


def test_lc300_requires_series() -> None:
    """Не подменяет серию мощностью и проверяет код из деталей при кратком заголовке."""
    filters = CarSearchFilters(brand="Toyota Land Cruiser 300")
    base = _listing("Toyota Land Cruiser").model_copy(
        update={"brand": "Toyota", "model": "land_cruiser", "source": "drom"}
    )
    assert matches(base, filters, allow_missing=True)
    assert not matches(base, filters)
    for title in ("Land Cruiser 300 3.4 AT", "LC300 2026", "Toyota Land Cruiser 300 Series"):
        assert score_listing(base.model_copy(update={"title": title}), filters) is not None
    for code in ("300", "J300", "VJA300", "FJA300W", "300 Series"):
        detail = base.model_copy(update={"extra": {"attributes": {"Поколение": code}}})
        assert matches(detail, filters) and score_listing(detail, filters) is not None
    for title in (
        "Land Cruiser 200 Series",
        "Land Cruiser 79 70 Series",
        "Land Cruiser Prado",
        "Land Cruiser 300 л.с.",
        "Land Cruiser 300 км",
        "Land Cruiser 300 000 ₽",
        "Land Cruiser",
        "LC300 J200",
    ):
        car = base.model_copy(update={"title": title, "description_original": "Также есть LC300"})
        assert not matches(car, filters)
        assert score_listing(car, filters) is None
    for text in ("Land Cruiser 300 л.с.", "Land Cruiser 300 км", "не Land Cruiser 300"):
        plain = CarSearchFilters(brand="Toyota Land Cruiser", search_request=text)
        assert resolve_catalog_model(plain).model == "Land Cruiser"


def test_drom_maybach() -> None:
    """Требует подтверждение Maybach внутри общей выдачи GLS."""
    filters = CarSearchFilters(brand="Mercedes-Benz Maybach GLS")
    regular = _listing("Mercedes-Benz GLS").model_copy(
        update={"source": "drom", "brand": "Mercedes-Benz", "model": "gls-class"},
    )
    maybach = regular.model_copy(update={"title": "Mercedes-Benz Maybach GLS 600"})
    assert score_listing(regular, filters) is None
    assert score_listing(maybach, filters) is not None


async def test_generation_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """Обходит выпуски без дублей и требует подтверждения поколения при финальном отборе."""
    filters = CarSearchFilters(brand="BMW X5 G05", city="Москва")
    current = _listing("BMW X5 IV (G05/G18)")
    older = _listing("BMW X5 III (F15)").model_copy(update={"external_id": "2"})
    unknown = _listing("BMW X5").model_copy(update={"source": "drom", "external_id": "3"})
    auto, drom = AutoRuProvider(), DromProvider()
    fetch_auto = AsyncMock(return_value=[current, older])
    fetch_drom = AsyncMock(return_value=[unknown, older])
    monkeypatch.setattr(auto, "fetch_listings", fetch_auto)
    monkeypatch.setattr(drom, "_fetch", fetch_drom)
    assert await auto.search(filters) == [current]
    assert await drom.search(filters) == [unknown]
    assert [urlsplit(call.args[0]).path for call in fetch_auto.await_args_list] == [
        "/moskva/cars/bmw/x5/23510867/all/",
        "/moskva/cars/bmw/x5/21307931/all/",
    ]
    assert urlsplit(fetch_drom.await_args_list[0].args[0]).path == "/moscow/bmw/x5/generation4/"
    assert score_listing(current, filters) is not None
    assert score_listing(older, filters) is None
    assert score_listing(unknown, filters) is None
    unknown.extra["attributes"] = {"Поколение": "4 поколение"}
    assert score_listing(unknown, filters) is not None
