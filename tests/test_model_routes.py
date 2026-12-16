import pytest
from app.domain.schemas import CarSearchFilters
from app.domain.taxonomy import matches_model_name
from app.providers.model_routes import catalog_search_path, find_model_route


def test_teramont_pro_uses_auto_ru_submodel_and_keeps_model_identity() -> None:
    """Ищет Pro в отдельной подмодели Auto.ru и не принимает обычный Teramont."""
    filters = CarSearchFilters(brand="Volkswagen", model="Teramont PRO", year_from=2026)
    assert catalog_search_path(filters, "auto_ru") == "volkswagen/teramont-pro"
    assert catalog_search_path(filters, "drom") == "volkswagen/teramont_pro"
    assert matches_model_name(
        "Volkswagen", "Teramont PRO", "Teramont", "Volkswagen Teramont Pro II (China Market)"
    )
    assert not matches_model_name("Volkswagen", "Teramont PRO", "Teramont", "Volkswagen Teramont I")


@pytest.mark.parametrize(
    ("request_name", "auto_ru", "drom"),
    [
        ("БМВ 5 серии", "bmw/5er", "bmw/5-series"),
        ("Ауди A6 allroad quattro", "audi/allroad", "audi/a6_allroad_quattro"),
        ("Мерседес С-класс", "mercedes/c_klasse", "mercedes-benz/c-class"),
        ("Зикр 001", "zeekr/001", "zeekr/001"),
        ("Фольксваген Туарег", "volkswagen/touareg", "volkswagen/touareg"),
        ("VW Terramont", "volkswagen/teramont", "volkswagen/teramont"),
        ("VW Terramont Pro", "volkswagen/teramont-pro", "volkswagen/teramont_pro"),
        ("Фольксваген Терамонт Про", "volkswagen/teramont-pro", "volkswagen/teramont_pro"),
        ("VW Терамонт Х", "volkswagen/teramont-x", "volkswagen/teramont_x"),
        ("VW Tiguan L", "volkswagen/tiguan-l", "volkswagen/tiguan_l"),
        ("VW Tayron X", "volkswagen/tayron-x", "volkswagen/tayron_x"),
        ("Киа Спортейдж", "kia/sportage", "kia/sportage"),
        ("Киа Сид", "kia/ceed", "kia/cee~d"),
        ("Хендай Санта Фе", "hyundai/santa_fe", "hyundai/santa_fe"),
        ("Мазда СХ-5", "mazda/cx_5", "mazda/cx-5"),
        ("Мазда 6", "mazda/6", "mazda/mazda6"),
        ("Ниссан X-Trail", "nissan/x_trail", "nissan/x-trail"),
        ("Шкода Кодиак", "skoda/kodiaq", "skoda/kodiaq"),
        ("Хавал Джолион", "haval/jolion", "haval/jolion"),
        ("Джили Кулрей", "geely/coolray", "geely/sx11"),
        ("Эксид VX", "exeed/vx", "cheryexeed/vx"),
        ("Танк 500", "tank/500", "tank/500"),
        ("Лисян L7", "lixiang/l7", "li/l7"),
        ("Лада Нива Тревел", "vaz/niva_travel", "lada/niva_travel"),
        ("УАЗ Пикап", "uaz/pickup", "uaz/pick-up"),
        ("Ленд Ровер Range Rover Evoque", "land_rover/evoque", "land_rover/range_rover_evoque"),
        ("Порше Cayenne Coupé", "porsche/cayenne", "porsche/cayenne_coupe"),
        ("Астон Мартин Vanquish", "aston_martin/v12", "aston_martin/vanquish"),
        ("Лексус РХ 350h", "lexus/rx-350h", "lexus/rx350h"),
        ("Мицубиси Delica D5", "mitsubishi/delica_d_5", "mitsubishi/delica_d_5"),
        ("Форд Ф-150", "ford/f_150", "ford/f150"),
        ("tyouta RAV 4", "toyota/rav_4", "toyota/rav4"),
        ("Тойота Хайлюкс", "toyota/hilux", "toyota/hilux_pick_up"),
        ("Бентли Бентайга", "bentley/bentayga", "bentley/bentayga"),
        ("Роллс Ройс Куллинан", "rolls_royce/cullinan", "rolls-royce/cullinan"),
        ("Астон Мартин One-77", "aston_martin/one_77", "aston_martin/one-77"),
        ("Феррари Пуросангве", "ferrari/purosangue", "ferrari/purosangue"),
        ("Ferrari 296 GTS", "ferrari/296_gtb", "ferrari/296_gts"),
    ],
)
def test_catalog_resolves_russian_search_on_both_marketplaces(
    request_name: str,
    auto_ru: str,
    drom: str,
) -> None:
    """Строит локальные маршруты для всех марок из справочников."""
    filters = CarSearchFilters(brand=request_name)
    assert catalog_search_path(filters, "auto_ru") == auto_ru
    assert catalog_search_path(filters, "drom") == drom


def test_mercedes_g_class_amg_uses_separate_auto_ru_section() -> None:
    """Направляет G 63 AMG в AMG-раздел Auto.ru и не путает его с обычным G-Class."""
    amg = CarSearchFilters(
        brand="Mercedes-Benz",
        model="G",
        modification="G 63 AMG",
    )
    assert catalog_search_path(amg, "auto_ru") == "mercedes/g_klasse_amg"
    assert catalog_search_path(amg, "drom") == "mercedes-benz/g-class"
    assert matches_model_name("Mercedes-Benz", "G", "G-Class AMG")
    assert not matches_model_name("Mercedes-Benz", "G-Class AMG", "G-Class")
    ordinary = CarSearchFilters(brand="Mercedes-Benz", model="G", modification="G 450 d")
    assert catalog_search_path(ordinary, "auto_ru") == "mercedes/g_klasse"
    package = CarSearchFilters(
        brand="Mercedes-Benz",
        model="G",
        modification="G 450 d AMG Line",
    )
    assert catalog_search_path(package, "auto_ru") == "mercedes/g_klasse"


def test_lexus_family_and_variants_keep_separate_routes() -> None:
    """Применяет точный индекс, только если он относится к запрошенному семейству."""
    family = CarSearchFilters(brand="Lexus", model="RX")
    variant = CarSearchFilters(brand="Lexus", model="RX", modification="350h")
    trim = CarSearchFilters(brand="Lexus", model="RX", modification="350 F Sport")
    assert catalog_search_path(family, "auto_ru") == "lexus/rx"
    assert catalog_search_path(family, "drom") is None
    assert catalog_search_path(variant, "auto_ru") == "lexus/rx-350h"
    assert catalog_search_path(variant, "drom") == "lexus/rx350h"
    assert catalog_search_path(trim, "auto_ru") == "lexus/rx"
    assert catalog_search_path(trim, "drom") is None
    assert matches_model_name("Lexus", "RX", "RX350h")
    assert matches_model_name("Lexus", "RX350h", "RX", "Lexus RX V 350h")
    assert not matches_model_name("Lexus", "RX350h", "RX", "Lexus RX V 350")
    assert not matches_model_name("Lexus", "RX450h", "RX", "Lexus RX 450h+")


def test_ferrari_variant_requires_evidence_in_family_results() -> None:
    """Сверяет вариант Ferrari, когда площадка использует общее имя модели."""
    assert matches_model_name("Ferrari", "296", "296 GTS")
    assert matches_model_name("Ferrari", "296 GTS", "296", "Ferrari 296 GTS")
    assert matches_model_name("Ferrari", "296 GTS", "296_gtb", "Ferrari 296 GTS")
    assert not matches_model_name("Ferrari", "296 GTS", "296", "Ferrari 296 GTB")
    assert not matches_model_name("Ferrari", "296 GTS", "296 GTB")
    assert not matches_model_name("Ferrari", "296 GTB", "296_gtb", "Ferrari 296 GTS")


@pytest.mark.parametrize(
    ("provider", "brand", "model", "html", "expected"),
    [
        (
            "drom",
            "ford",
            "F-150",
            '<a href="/ford/f150/">F150</a>',
            "https://auto.drom.ru/ford/f150/",
        ),
        (
            "drom",
            "mazda",
            "CX-5",
            '<a href="/mazda/cx-5/">CX-5</a>',
            "https://auto.drom.ru/mazda/cx-5/",
        ),
        (
            "auto_ru",
            "ford",
            "F-150",
            '<a href="/samara/cars/ford/f_150/used/">F-150</a>',
            "https://auto.ru/cars/ford/f_150/",
        ),
        (
            "auto_ru",
            "toyota",
            "RAV4",
            '<a href="/cars/toyota/rav_4/new/">RAV 4</a>',
            "https://auto.ru/cars/toyota/rav_4/",
        ),
    ],
)
def test_model_routes_come_from_each_marketplace(
    provider,
    brand,
    model,
    html,
    expected,
):
    assert find_model_route(html, brand=brand, model=model, provider=provider) == expected


def test_untrusted_or_ambiguous_routes_are_not_used():
    html = (
        '<a href="https://evil.example/ford/f150/">F150</a>'
        '<a href="/ford/f150/">F150</a><a href="/ford/another/">F150</a>'
    )
    assert find_model_route(html, brand="ford", model="F-150", provider="drom") is None
