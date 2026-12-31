"""Normalize structured records and explicit units while retaining original values."""

import re
from copy import deepcopy
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from app.domain.errors import InvalidListing
from app.domain.schemas import CarListing

COUNTRIES = {
    "germany": "DE",
    "deutschland": "DE",
    "германия": "DE",
    "독일": "DE",
    "korea": "KR",
    "south korea": "KR",
    "корея": "KR",
    "대한민국": "KR",
    "한국": "KR",
    "japan": "JP",
    "china": "CN",
    "uae": "AE",
    "оаэ": "AE",
    "usa": "US",
    "сша": "US",
    "russia": "RU",
    "россия": "RU",
}
CURRENCIES = {
    "eur": "EUR",
    "€": "EUR",
    "usd": "USD",
    "$": "USD",
    "us$": "USD",
    "krw": "KRW",
    "원": "KRW",
    "₩": "KRW",
    "rub": "RUB",
    "руб": "RUB",
    "руб.": "RUB",
    "₽": "RUB",
    "rur": "RUB",
    "jpy": "JPY",
    "cny": "CNY",
    "aed": "AED",
}
KW_TO_HP = Decimal("1.3596216173")


def parse_decimal(value: Any) -> Decimal:
    """Строго разбирает десятичное число; неоднозначные разделители требуют явного locale.

    :param value: Исходное значение для проверки.
    :returns: Числовое значение для расчёта.
    :raises InvalidListing: Карточка не соответствует требованиям к объявлению.
    """
    if isinstance(value, bool):
        raise InvalidListing("boolean is not a monetary amount")
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise InvalidListing("invalid decimal number") from exc
    if not result.is_finite():
        raise InvalidListing("amount must be finite")
    return result


def normalize_currency(value: str) -> str:
    """Приводит обозначение валюты к трёхбуквенному коду.

    :param value: Исходное значение для проверки.
    :returns: Код валюты.
    """
    token = value.strip().casefold()
    return CURRENCIES.get(token, token.upper())


def parse_number(value: Any, country: str = "", *, integer: bool = False) -> Decimal:
    """Извлекает число из текста с учётом страны и целочисленности.

    :param value: Исходное значение для проверки.
    :param country: Страна размещения объявления.
    :param integer: Целая часть числа.
    :returns: Числовое значение для расчёта.
    """
    if not isinstance(value, str):
        return parse_decimal(value)
    token = re.sub(r"[\s\u00a0\u202f']", "", value)
    # Grouping is accepted only when every group contains exactly three digits.
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", token):
        token = token.replace(",", "")
    elif country in {"DE", "RU"} and re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?", token):
        token = token.replace(".", "").replace(",", ".")
    elif integer and re.fullmatch(r"\d{1,3}(?:\.\d{3})+", token):
        token = token.replace(".", "")
    elif country in {"DE", "RU"} and re.fullmatch(r"\d+,\d{1,2}", token):
        token = token.replace(",", ".")
    return parse_decimal(token)


def parse_price(
    value: Any,
    currency: str | None = None,
    *,
    country: str = "",
) -> tuple[Decimal, str]:
    """Выделяет цену и валюту из текста или структуры.

    :param value: Исходное значение для проверки.
    :param currency: Валюта цены.
    :param country: Страна размещения объявления.
    :returns: Цена и валюта.
    :raises InvalidListing: Карточка не соответствует требованиям к объявлению.
    """
    explicit = normalize_currency(currency) if currency else None
    detected = None
    multiplier = Decimal(1)
    if isinstance(value, str):
        token = value.strip()
        if "만원" in token:
            detected, multiplier = "KRW", Decimal(10000)
            token = token.replace("만원", "")
        else:
            # Longer symbols/codes first, so US$ is not mistaken for $.
            for symbol in sorted(CURRENCIES, key=len, reverse=True):
                if symbol.casefold() in token.casefold():
                    detected = CURRENCIES[symbol]
                    token = re.sub(re.escape(symbol), "", token, flags=re.IGNORECASE)
                    break
        value = token.strip()
    if explicit and detected and explicit != detected:
        raise InvalidListing("price currency conflicts with declared currency")
    resolved = explicit or detected
    if not resolved:
        raise InvalidListing("price currency is required")
    return parse_number(value, country) * multiplier, resolved


def parse_mileage(value: Any, *, country: str = "") -> int:
    """Преобразует пробег в километры.

    :param value: Исходное значение для проверки.
    :param country: Страна размещения объявления.
    :returns: Пробег в километрах.
    :raises InvalidListing: Карточка не соответствует требованиям к объявлению.
    """
    multiplier = Decimal(1)
    if isinstance(value, str):
        token = value.casefold().strip()
        if re.search(r"(?:mi|miles?)\s*$", token):
            multiplier = Decimal("1.609344")
            token = re.sub(r"(?:mi|miles?)\s*$", "", token)
        else:
            token = re.sub(r"(?:km|км|킬로미터)\s*$", "", token)
        if "만" in token:
            multiplier *= Decimal(10000)
            token = token.replace("만", "")
        value = token
    result = parse_number(value, country, integer=True) * multiplier
    if result < 0:
        raise InvalidListing("mileage must be nonnegative")
    if multiplier == 1 and result != result.to_integral_value():
        raise InvalidListing("mileage in kilometers must be a whole number")
    return int(result.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def normalize_listing(
    payload: dict[str, Any],
    *,
    source: str,
    country: str | None = None,
) -> CarListing:
    """Собирает и проверяет карточку объявления из нормализованных полей.

    :param payload: Данные операции до сериализации.
    :param source: Источник данных.
    :param country: Страна размещения объявления.
    :returns: Карточка автомобиля с данными источника.
    """
    raw, data = deepcopy(payload), deepcopy(payload)
    aliases = {
        "id": "external_id",
        "make": "brand",
        "mileage": "mileage_km",
        "price_amount": "price",
        "image_urls": "photos",
        "original_url": "source_url",
        "url": "source_url",
        "engine_cc": "engine_volume_cm3",
        "fuel": "fuel_type",
        "description": "description_original",
    }
    for old, new in aliases.items():
        if old in data:
            data.setdefault(new, data.pop(old))
    data["source"] = source
    code = country or data.get("country", "")
    code = COUNTRIES.get(str(code).strip().casefold(), str(code).strip().upper())
    data["country"] = code
    data["price"], data["currency"] = parse_price(
        data.get("price"), data.get("currency"), country=code
    )
    if data.get("mileage_km") is not None:
        data["mileage_km"] = parse_mileage(data["mileage_km"], country=code)
    if data.get("power_kw") is not None:
        power = data["power_kw"]
        if isinstance(power, str):
            power = re.sub(r"\s*(?:kw|квт)\s*$", "", power, flags=re.IGNORECASE)
        data["power_kw"] = parse_number(power, code)
        if data.get("power_hp") is None:
            data["power_hp"] = (data["power_kw"] * KW_TO_HP).quantize(Decimal("0.01"))
    if isinstance(data.get("power_hp"), str):
        data["power_hp"] = parse_number(
            re.sub(r"\s*(?:hp|ps|л\.?\s*с\.?|마력)\s*$", "", data["power_hp"], flags=re.IGNORECASE),
            code,
        )
    if isinstance(data.get("engine_volume_cm3"), str):
        token = re.sub(r"\s*(?:cm3|cm³|cc|см3|см³)\s*$", "", data["engine_volume_cm3"])
        data["engine_volume_cm3"] = parse_number(token, code, integer=True)
    data["originals"] = raw
    data.setdefault(
        "provenance",
        {"provider": source, "method": "structured_record", "verification": "unverified"},
    )
    known = CarListing.model_fields
    extra = dict(data.pop("extra", {}))
    for key in list(data):
        if key not in known:
            extra[key] = data.pop(key)
    data["extra"] = extra
    return CarListing.model_validate(data)
