import json
from decimal import Decimal

import pytest
from app.catalog.model_identity import resolve_catalog_model
from app.domain.fuel import allows_petrol_hybrids
from app.domain.mail_thread import EmailSearchRequest
from app.domain.schemas import CarListing
from app.llm.vehicle_request import MailKind, classify_mail, extract_request
from app.offers.search.attempts import offer_search_attempts
from app.offers.search.mileage import apply_mileage_default
from app.offers.selection.eligibility import listing_rejections
from app.providers.base import matches
from app.providers.model_routes import catalog_search_path


@pytest.mark.parametrize(
    ("subject", "body", "expected"),
    [
        (
            "RE: Fwd: Zeekr 8X",
            "Только 70 кВтч\n-----Original Message-----\nFrom: sales@example.org\nТолько Hyper",
            "Только 70 кВтч",
        ),
        (
            "Re: Zeekr 8X",
            "Только Hyper\nОт: Менеджер\nОтправлено: вчера\nТема: Zeekr 8X\nТолько 70 кВтч",
            "Только Hyper",
        ),
        (
            "Re: BMW X5",
            "Спасибо, не нужно\nOn Monday, sales wrote:\n> Найдите BMW X5",
            "Спасибо, не нужно",
        ),
        ("Re: Fwd: BMW X5", "> Найдите BMW X5", ""),
        ("Камри", "> Нужна новая\n> Чёрная\n>> Старое предложение", "Нужна новая\nЧёрная"),
        ("Камри", "> Найдите Камри\n\nЗаявка отменена", ""),
        ("Камри", "> On Monday, sales wrote:\n> Найдите Камри", ""),
        ("Камри", "Отменяю заявку\n> Найдите Камри", "Отменяю заявку"),
        ("Fwd: BMW X5", "Для информации\n> Найдите BMW X5", "Для информации"),
        ("Fwd: BMW X5", "> Нужна белая\n>> Только чёрная", "Нужна белая"),
    ],
)
def test_current_note_takes_priority(subject: str, body: str, expected: str) -> None:
    """Ответы и новые указания в пересылке не наследуют запрос из цитаты."""
    assert EmailSearchRequest(subject, body).current() == EmailSearchRequest(subject, expected)


def test_forward_without_comment_keeps_innermost_request_and_its_subject() -> None:
    """Пропускает подпись и пустые обёртки, сохраняя актуальный запрос из Mail.ru."""
    request = EmailSearchRequest(
        "Fwd: FW: Заявка",
        "Отправлено из мобильной Почты Mail\n-------- Пересылаемое сообщение --------\n"
        "От: Коллега <a@example.org>\nКому: b@example.org\nТема: FW: Заявка\n"
        "> ---------- Forwarded message ---------\n> From: client@example.org\n"
        "> Subject: Zeekr 8X\n>\n> Ищу Shadow в Москве\n>> Только Hyper",
    )
    assert request.current() == EmailSearchRequest("Zeekr 8X", "Ищу Shadow в Москве")


@pytest.mark.parametrize(
    ("model", "restyling"),
    [("GLE рестайлинг", "any"), ("GLE новый ристалинг", "any"), ("GLE 2-й рестайлинг", 2)],
)
async def test_extract_separates_restyling_from_the_model(model: str, restyling: str | int) -> None:
    """Исправляет наблюдаемый ответ модели, сохраняя запрошенный рестайлинг."""
    filters = await extract_request(
        f"Здравствуйте, хочу Mercedes-Benz {model}",
        Client({"brand": "Mercedes-Benz", "model": model}),
    )
    assert filters.model == "GLE"
    assert filters.restyling == restyling


@pytest.mark.parametrize("badge", ['"V"', "V"])
async def test_extracts_escalade_v_power_and_explicit_horsepower(badge: str) -> None:
    """Сохраняет версию Escalade V и обязательную мощность из текста письма."""
    filters = await extract_request(
        f"Cadillac Escalade {badge}, без пробега, ТОЛЬКО 690 Л.С.",
        Client({"brand": "Cadillac", "model": "Escalade", "max_mileage_km": 0}),
    )
    assert (filters.model, filters.modification, filters.power_hp) == ("Escalade", "V", 690)
    filters = apply_mileage_default(resolve_catalog_model(filters))
    assert filters.max_mileage_km == 1000
    car = CarListing(
        source="avtonika", external_id="1", brand="Cadillac", model="Escalade-V",
        title="Cadillac Escalade-V", year=2026, mileage_km=20, power_hp=Decimal(691),
        price=Decimal(26_990_000), currency="RUB", country="RU",
    )
    assert not list(listing_rejections(car, filters))
    car.power_hp = Decimal(690)
    assert not list(listing_rejections(car, filters))
    car.power_hp = Decimal(689)
    assert list(listing_rejections(car, filters)) == ["power_hp"]


class Client:
    def __init__(self, value: dict) -> None:
        self.value = value

    async def complete(self, messages: list[dict[str, str]]) -> str:
        return json.dumps(self.value)


@pytest.mark.parametrize(
    ("brand", "combined", "model", "trim", "path"),
    [
        ("Zeekr", "8X / Yao Ying", "8X", "Yao Ying", "zeekr/8x"),
        ("BMW", "X5/M Sport", "X5", "M Sport", "bmw/x5"),
        (
            "Chery",
            "Tiggo 7 Pro Max / Ultimate",
            "Tiggo 7 Pro Max",
            "Ultimate",
            "chery/tiggo_7_pro_max",
        ),
    ],
)
async def test_combined_model_and_trim_match_listing_on_retry(
    brand: str,
    combined: str,
    model: str,
    trim: str,
    path: str,
) -> None:
    """Поиск сохраняет маршрут модели и снимает только требование комплектации при повторе."""
    filters = await extract_request(
        f"Поиск {brand} {combined} новый",
        Client({"brand": brand, "model": combined, "year_from": 2026}),
    )
    assert (filters.model, filters.trim) == (model, trim)
    assert catalog_search_path(filters, "auto_ru") == path
    car = CarListing(
        source="auto_ru",
        external_id="1",
        brand=brand,
        model=model,
        year=2026,
        mileage_km=1,
        price=Decimal(11_450_000),
        currency="RUB",
        country="RU",
        extra={"equipment_display": trim},
    )
    assert matches(car, filters) and not list(listing_rejections(car, filters))
    car.extra = {"equipment_display": "Standard"}
    assert list(listing_rejections(car, filters)) == ["trim"]
    relaxed = next(f for f in offer_search_attempts(filters) if f.year_from == 2026 and not f.trim)
    assert relaxed.model == model and not list(listing_rejections(car, relaxed))


@pytest.mark.parametrize(
    ("brand", "model", "expected"),
    [
        ("BMW", "X5 / X6", "X5 / X6"),
        ("Rolls-Royce", "20/25", "20/25"),
        ("Toyota", "Camry 75/85", "Camry"),
    ],
)
async def test_slash_in_model_is_not_always_a_trim(brand: str, model: str, expected: str) -> None:
    """Не принимает альтернативную модель, часть названия или индекс кузова за комплектацию."""
    filters = await extract_request(
        f"Ищу {brand} {model}",
        Client({"brand": brand, "model": model}),
    )
    assert filters.model == expected and filters.trim is None


@pytest.mark.parametrize(
    ("model", "modification"),
    [("LM", "350"), ("LM 350", None), ("LM", "LM 350")],
)
async def test_lm_350_matches_confirmed_hybrid(model: str, modification: str | None) -> None:
    """Пропускает подтверждённую LM 350h на обоих этапах, сохраняя ограничения заявки."""
    filters = await extract_request(
        "Ищу Lexus LM 350, 26 год, чёрный с белым салоном",
        Client({
            "brand": "Lexus",
            "model": model,
            "modification": modification,
            "year_from": 2026,
            "color": "чёрный",
            "interior_colors": ["white"],
        }),
    )
    assert catalog_search_path(filters, "drom") == "lexus/lm350h"
    assert filters.color == "black" and filters.interior_colors == ["white"]
    car = CarListing(
        source="avito",
        external_id="8456304193",
        brand="Lexus",
        model="LM",
        title="Lexus LM 2.5 CVT, 2026, 10 км",
        color="black",
        year=2026,
        price=Decimal(17_400_000),
        currency="RUB",
        country="RU",
        extra={"attributes": {"Модификация": "LM 350h 2.5 4WD CVT (250 л.с.)"}},
    )
    assert matches(car, filters) and not list(listing_rejections(car, filters))
    for badge in ("LM 500h", "LM 300h", ""):
        car.extra = {"attributes": {"Модификация": badge}}
        assert not matches(car, filters) and "model" in listing_rejections(car, filters)
    car.title = "Lexus LM 350h II"
    assert matches(car, filters) and not list(listing_rejections(car, filters))


@pytest.mark.parametrize(
    ("model", "year", "note"),
    [("LM", 2023, ""), ("LM", 2026, "без гибридов"), ("RX", 2026, "")],
)
async def test_keep_explicit_lexus_badge(model: str, year: int, note: str) -> None:
    """Сохраняет индекс 350 для других серий, старых выпусков и запрета гибридов."""
    filters = await extract_request(
        f"Lexus {model} 350, {year} {note}",
        Client({"brand": "Lexus", "model": model, "modification": "350", "year_from": year}),
    )
    assert filters.modification == "350"


@pytest.mark.parametrize(
    ("text", "model", "modification", "expected"),
    [
        ("Mercedes-Benz Е 300", "Е 300", None, "E 300"),
        ("Mercedes-Benz E350", "E-Class", "350", "E 350"),
        ("Mercedes-Benz E 300 или E 350", "E300", "300", "E 300 или E 350"),
        ("Mercedes-Benz E 300e", "E300e", None, None),
    ],
)
async def test_extract_mercedes_e_class_and_requested_variants(
    text: str,
    model: str,
    modification: str | None,
    expected: str | None,
) -> None:
    """Сохраняет оба допустимых индекса и отличает E 300e от E 300."""
    filters = await extract_request(
        text,
        Client({"brand": "Mercedes-Benz", "model": model, "modification": modification}),
    )
    assert filters.model == ("E-Class" if expected else "E300E")
    assert filters.modification == expected


@pytest.mark.parametrize(
    ("request_text", "allowed"),
    [
        ("бензин, новый в наличии", True),
        ("бензин, гибриды не исключаю", True),
        ("не только бензин, можно гибрид", True),
        ("не только   бензин, можно гибрид", True),
        ("только бензиновые гибриды", True),
        ("бензин, не нужен гибрид", False),
        ("бензин, не рассматриваем гибриды", False),
        ("бензин без гибридов", False),
        ("бензин, не гибрид", False),
        ("бензин, гибриды не рассматриваем", False),
        ("бензин, исключить гибриды", False),
        ("только бензин", False),
    ],
)
async def test_petrol_hybrid_exclusions_survive_extraction(
    request_text: str,
    allowed: bool,
) -> None:
    """Проверяет исходный запрет, даже если модель вернула только тип топлива."""
    filters = await extract_request(
        f"Mercedes-Benz E 300 {request_text}",
        Client({"brand": "Mercedes-Benz", "model": "E-Class", "fuel_type": "petrol"}),
    )
    assert allows_petrol_hybrids(filters) is allowed


@pytest.mark.parametrize("gearbox", ["Коробка робот", "КПП: DSG", "коробка роботизированная"])
async def test_explicit_robot_overrides_wrong_automatic_from_model(gearbox: str) -> None:
    """Явный робот не превращается в общий фильтр автоматических коробок."""
    filters = await extract_request(
        f"Porsche Panamera, {gearbox}",
        Client({"brand": "Porsche", "model": "Panamera", "transmission": "automatic"}),
    )
    assert filters.transmission == "robot"


async def test_explicit_gearbox_choices_survive_extraction() -> None:
    """Сохраняет второй вариант, когда первым в письме явно указан робот."""
    filters = await extract_request(
        "Haval Jolion, коробка робот или автомат",
        Client({"brand": "Haval", "model": "Jolion", "transmission": "robot или automatic"}),
    )
    assert filters.transmission == "robot или automatic"


@pytest.mark.asyncio
async def test_new_car_required_even_if_agent_groups_it_with_price_wish():
    result = await extract_request(
        "Нужен новый автомобиль Lexus RX 300, желательно подешевле",
        Client(
            {
                "brand": "Lexus",
                "model": "RX",
                "modification": "300",
                "preferences": "Новый автомобиль, желательно подешевле",
            }
        ),
    )
    assert result.vehicle_condition == "new"


@pytest.mark.asyncio
async def test_optional_new_car_is_not_a_hard_requirement():
    result = await extract_request(
        "Нужен Lexus RX 300, желательно новый автомобиль",
        Client({"brand": "Lexus", "model": "RX", "preferences": "желательно новый автомобиль"}),
    )
    assert result.vehicle_condition is None


@pytest.mark.parametrize(
    ("text", "year_to", "expected"),
    [
        ("Lexus RX 300, 2025 год", None, (None, 2025, None)),
        ("Lexus RX 300, MY2025", 2025, (2025, None, None)),
        ("Lexus RX 300, MY2025, выпуск строго 2025 года", 2025, (2025, 2025, 2025)),
    ],
)
async def test_extract_production_year_bounds(
    text: str,
    year_to: int | None,
    expected: tuple[int | None, int | None, int | None],
) -> None:
    """Убирает ошибочные границы для модельного года, сохраняя явно указанный год выпуска."""
    response = {"brand": "Lexus", "model": "RX300", "year_from": 2025, "year_to": year_to}
    filters = await extract_request(text, Client(response))
    assert (filters.model_year, filters.year_from, filters.year_to) == expected


@pytest.mark.asyncio
async def test_extract_does_not_invent_mileage_limit() -> None:
    result = await extract_request("Нужна Audi A8", Client({"brand": "Audi", "model": "A8"}))
    assert result.max_mileage_km is None


async def test_extract_preserves_explicit_production_year_and_minimum_displacement() -> None:
    """Хранит явно заданный год выпуска и нижнюю границу рабочего объёма."""
    filters = await extract_request(
        "Audi Q7 MY2027, от 2026 года выпуска, мотор от 3 л",
        Client({"brand": "Audi", "model": "Q7", "year_from": 2026, "engine_volume_cm3": 3000}),
    )
    assert (filters.model_year, filters.year_from) == (2027, 2026)
    assert filters.engine_volume_cm3 == 3000 and filters.nominal_engine_volume_cm3 is None


@pytest.mark.asyncio
async def test_extract_preserves_mileage() -> None:
    result = await extract_request(
        "Audi A8 до 15 тыс.", Client({"brand": "Audi", "model": "A8", "max_mileage_km": 15000})
    )
    assert result.max_mileage_km == 15_000


@pytest.mark.parametrize(
    ("model", "trim"),
    [("X6 40d", None), ("X6 40d / M Sport", "M Sport")],
)
async def test_extract_separates_bmw_model_and_modification(model: str, trim: str | None) -> None:
    """Сохраняет индекс двигателя при отделении комплектации от названия модели."""
    result = await extract_request(
        f"BMW {model}",
        Client({"brand": "BMW", "model": model, "power_hp": 352}),
    )
    assert (result.model, result.modification, result.power_hp) == ("X6", "40d", 352)
    assert result.trim == trim


@pytest.mark.asyncio
async def test_extract_accepts_list_of_preferences() -> None:
    result = await extract_request(
        "Audi A8, предпочтительно чёрный цвет",
        Client({"brand": "Audi", "model": "A8", "preferences": ["чёрный цвет", "кожа"]}),
    )
    assert result.preferences == "чёрный цвет; кожа"


@pytest.mark.asyncio
async def test_extract_rejects_invalid_preferences_list() -> None:
    with pytest.raises(ValueError):
        await extract_request(
            "Audi A8", Client({"brand": "Audi", "model": "A8", "preferences": ["кожа", 1]})
        )


@pytest.mark.asyncio
async def test_reject_missing_model() -> None:
    with pytest.raises(ValueError):
        await extract_request("Audi", Client({"brand": "Audi"}))


@pytest.mark.asyncio
async def test_classification_rejects_invalid_values() -> None:
    assert (
        await classify_mail("Заявка", "Найдите Audi A8", Client({"kind": "request"}))
        == MailKind.REQUEST
    )
    with pytest.raises(ValueError):
        await classify_mail("Тема", "Текст", Client({"kind": "maybe"}))
