"""Проверки справочника Авито и передачи условий от заявки до карточки."""

from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import pytest
from app.domain.errors import InvalidListing
from app.domain.generation_catalog import model_generations
from app.domain.schemas import CarSearchFilters
from app.parsers.avito import build_search_url, is_search_destination, parse_avito_listing
from app.providers.avito_catalog import AVITO_MODELS, avito_search_text
from app.providers.avito_paths import AVITO_BRAND_PATHS, AVITO_MODEL_PATHS
from app.providers.base import matches
from app.providers.model_identity import resolve_catalog_model
from app.services.leasing_selection import score_listing
from scrapling import Selector


def _query(filters: CarSearchFilters) -> str:
    """Разбирает конечный URL и исключает утечку других параметров из текста."""
    url = urlsplit(build_search_url(filters))
    assert (url.scheme, url.netloc, url.path) == ("https", "www.avito.ru", "/rossiya/avtomobili")
    params = parse_qs(url.query)
    assert list(params) == ["q"] and len(params["q"]) == 1
    return params["q"][0]


def test_catalog_queries() -> None:
    """Проверяет все пары, включая составные марки и специальные символы."""
    assert len({brand for brand, _ in AVITO_MODELS}) >= 69
    assert len(AVITO_MODELS) >= 1000
    for (brand, model), label in AVITO_MODELS.items():
        expected = f"{brand} {label}"
        assert _query(CarSearchFilters(brand=brand, model=model)) == expected
        assert _query(CarSearchFilters(brand=f"{brand} {model}")) == expected


def test_direct_catalog_preserves_vehicle_and_page() -> None:
    """Прямые ссылки остаются в заданной марке и не разрешают сменить страницу или сортировку."""
    for (brand, model), label in AVITO_MODELS.items():
        filters = CarSearchFilters(brand=brand, model=model, sort_by_price=True)
        url = build_search_url(filters, page=2, prefer_catalog=True)
        path = AVITO_MODEL_PATHS.get((brand, label))
        if not path:
            assert url == build_search_url(filters, page=2)
            continue
        assert path.split("/")[0] == AVITO_BRAND_PATHS[brand].partition("-ASg")[0]
        assert urlsplit(url).path == f"/all/avtomobili/{path}"
        assert parse_qs(urlsplit(url).query) == {"s": ["1"], "p": ["2"]}
        assert is_search_destination(url, url.replace("s=1", "f=ASgBAg"))
        assert not is_search_destination(url, url.replace("p=2", "p=3"))
        assert not is_search_destination(url, url.replace("s=1", "s=2"))


@pytest.mark.parametrize(
    ("name", "path"),
    [
        ("Lada Vesta", "vaz_lada/vesta"),
        ("Li Auto L7", "lixiang/l7"),
        ("BMW 5-Series", "bmw/5_seriya"),
        ("Mercedes-Benz S-Class", "mercedes-benz/s-klass"),
        ("Toyota RAV4", "toyota/rav4"),
        ("Geely Monjaro", "geely/monjaro"),
    ],
)
def test_avito_model_paths(name: str, path: str) -> None:
    """Проверяет названия каталога с нестандартными сегментами марки или модели."""
    url = build_search_url(CarSearchFilters(brand=name), city_slug="samara", prefer_catalog=True)
    assert url.startswith(f"https://www.avito.ru/samara/avtomobili/{path}-ASg")
    assert not is_search_destination(url, url.replace("samara", "moskva"))
    assert not is_search_destination(url, url + "x")
    assert not is_search_destination(url, url + "?q=another")


def test_catalog_generations() -> None:
    """Проверяет все поколения и коды без подстановки первого кузова при выборе номера."""
    checked = set()
    for (brand, model), name in AVITO_MODELS.items():
        for generation in model_generations(brand, model):
            if generation in checked:
                continue
            checked.add(generation)
            for code in generation.codes:
                filters = CarSearchFilters(brand=brand, model=f"{model} {code}")
                assert _query(filters) == f"{brand} {name} {code}"
                assert _query(resolve_catalog_model(filters)) == _query(filters)
            roman = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII")[generation.number - 1]
            numbered = CarSearchFilters(
                brand=brand, model=f"{model} {generation.number}-е поколение"
            )
            assert _query(numbered) == f"{brand} {name} {roman}"
    assert len(checked) >= 124


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("БМВ Х5 G18 рестайлинг", "BMW X5 G18 рестайлинг"),
        ("БМВ 5 серии G60", "BMW 5 серия G60"),
        ("Мерседес GLE Купе C167", "Mercedes-Benz GLE Coupe C167"),
        ("Мерседес E-Class W214", "Mercedes-Benz E-Класс W214"),
        ("МБ Эс класс Лонг 223", "Mercedes-Benz S-Класс W223"),
        ("Мерс ГЛЕ Купе C167", "Mercedes-Benz GLE Coupe C167"),
        ("Мерседес Бенз Вито", "Mercedes-Benz Vito"),
        ("МБ Марко Поло", "Mercedes-Benz Marco Polo"),
        ("МБ Майбах S-Класс", "Mercedes-Benz Maybach S-Класс"),
        ("MB CLK", "Mercedes-Benz CLK-Класс"),
        ("Мерседес АМГ GT SUV", "Mercedes-Benz AMG GT SUV"),
        ("Тойота Ленд Крузер 300", "Toyota Land Cruiser 300"),
        ("Toyota LC300", "Toyota Land Cruiser 300"),
        ("Мерседес Майбах GLS", "Mercedes-Benz Maybach GLS"),
        ("Ленд Ровер Рендж Ровер Спорт L461", "Land Rover Range Rover Sport L461"),
        ("Ауди Q7 4M рестайлинг 2", "Audi Q7 4M рестайлинг 2"),
        ("Лексус LX600 J300", "Lexus LX 600 J300"),
        ("Porsche Cayenne Coupe", "Porsche Cayenne Coupe"),
        ("Воя Фри+", "Voyah Free+"),
        ("Хончи E-HS9", "Hongqi E-HS9"),
        ("VW Terramont", "Volkswagen Teramont"),
        ("VW Террамонт Х", "Volkswagen Teramont X"),
        ("Линк энд ко 900", "Lynk & Co 900"),
        ("BMW Unknown+ &other=x", "BMW Unknown+ &other=x"),
    ],
)
def test_avito_names(name: str, expected: str) -> None:
    """Учитывает названия по-русски, версию и явно указанный рестайлинг."""
    assert _query(CarSearchFilters(brand=name)) == expected


def test_request_parts() -> None:
    """Восстанавливает версию из письма или полей, не передаёт на площадку текст письма."""
    filters = CarSearchFilters(
        brand="VW",
        model="Terramont",
        search_request="Нужен VW Teramont Pro, ответить клиенту по почте",
    )
    assert _query(filters) == "Volkswagen Teramont Pro"
    assert filters.model == "Terramont"
    assert _query(CarSearchFilters(brand="VW Teramont", trim="Pro")) == "Volkswagen Teramont Pro"
    assert _query(CarSearchFilters(brand="Lexus RX", modification="350h")) == "Lexus RX 350h"
    assert _query(CarSearchFilters(brand="Mercedes E-Class", modification="E300")) == (
        "Mercedes-Benz E 300"
    )
    assert _query(CarSearchFilters(brand="BMW X5", modification="G05")) == "BMW X5 G05"
    assert _query(CarSearchFilters(brand="BMW X5", search_request="F15 или G05")) == "BMW X5"
    assert _query(CarSearchFilters(brand="BMW X5", search_request="не X5 M")) == "BMW X5"
    assert _query(CarSearchFilters(brand="BMW X5", search_request="BMW X5 M Sport")) == "BMW X5"
    assert _query(CarSearchFilters(brand="BMW")) == "BMW"
    assert _query(CarSearchFilters(model="DBX")) == "DBX"
    with pytest.raises(InvalidListing):
        avito_search_text(CarSearchFilters(restyling="any"))


@pytest.mark.parametrize(
    ("title", "family", "expected"),
    [
        ("Volkswagen Teramont Pro", "Teramont", "Teramont Pro"),
        ("Volkswagen Teramont X", "Teramont", "Teramont X"),
        ("Volkswagen Teramont", "Teramont", "Teramont"),
        ("Mercedes-Benz GLE Coupe", "GLE", "GLE Coupe"),
        ("Land Rover Range Rover Sport", "Range Rover", "Range Rover Sport"),
        ("BMW X5 M Sport", "X5", "X5"),
    ],
)
def test_avito_listing_variant(title: str, family: str, expected: str) -> None:
    """Уточняет семейство по заголовку самой машины при импорте ссылки для КП."""
    html = f"""
    <h1>{title} 3.0 AT, 2025</h1>
    <ul data-marker="item-view/item-params"><li>Модель: {family}</li></ul>
    """
    listing = parse_avito_listing(Selector(html), page_url="/moskva/avtomobili/car_12345678")
    assert listing.model == expected


def test_escalade_v_search() -> None:
    """Поиск мощного Escalade ведёт в отдельный каталог и принимает карточку GMT 1XX."""
    filters = resolve_catalog_model(
        CarSearchFilters(brand="Cadillac Escalade V", power_hp=Decimal(690)),
    )
    url = build_search_url(filters, prefer_catalog=True)
    assert "/cadillac/escalade-v-ASg" in url
    assert _query(CarSearchFilters(brand="Cadillac Escalade V", power_hp=Decimal(420))) == (
        "Cadillac Escalade V"
    )
    html = """
    <h1>Cadillac Escalade-V 6.2 AT, 2024</h1>
    <span data-marker="item-view/item-price">18 400 000 ₽</span>
    <ul data-marker="item-view/item-params">
      <li>Поколение: GMT 1XX (2022—2026)</li>
      <li>Модификация: 6.2 V8 4WD AT (691 л.с.)</li>
    </ul>
    """
    listing = parse_avito_listing(Selector(html), page_url="/moskva/avtomobili/car_12345678")
    assert matches(listing, filters, allow_missing=True)
    assert score_listing(listing, filters) is not None


def test_generation_in_avito_card() -> None:
    """Подтверждает кузов в характеристиках и игнорирует упоминание другого в описании."""
    html = """
    <h1>BMW X5 3.0 AT, 2023</h1>
    <span data-marker="item-view/item-price">8 500 000 ₽</span>
    <ul data-marker="item-view/item-params">
      <li>Марка: BMW</li><li>Модель: X5</li><li>Поколение: IV (G05) Рестайлинг</li>
    </ul>
    <div data-marker="item-view/item-description">Сравнение с F15</div>
    """
    listing = parse_avito_listing(Selector(html), page_url="/moskva/avtomobili/car_12345678")
    filters = resolve_catalog_model(CarSearchFilters(brand="BMW X5 G05 рестайлинг"))
    assert score_listing(listing, filters) is not None
    assert score_listing(listing, CarSearchFilters(brand="BMW X5 F15")) is None


@pytest.mark.parametrize(
    "fields",
    [
        '<ul data-marker="item-view/item-params"><li>Поколение: 4</li></ul>',
        '<script type="application/ld+json">{"@type":"Car","model":"X5 G05"}</script>',
    ],
)
def test_generation_only_in_structured_data(fields: str) -> None:
    """Сохраняет подтверждение поколения, если заголовок содержит лишь семейство."""
    html = '<h1>BMW X5</h1><span data-marker="item-view/item-price">8000000 ₽</span>' + fields
    listing = parse_avito_listing(Selector(html), page_url="/moskva/avtomobili/car_12345678")
    assert score_listing(listing, CarSearchFilters(brand="BMW X5 G05")) is not None
    assert score_listing(listing, CarSearchFilters(brand="BMW X5 F15")) is None
