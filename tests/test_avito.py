"""Проверяет формирование запросов и проверку ссылок Avito."""

from urllib.parse import parse_qs, urlsplit

import pytest
from app.domain.errors import InvalidListing
from app.domain.schemas import CarSearchFilters
from app.parsers.avito import build_search_url, validate_listing_url


def test_search_encodes_brand_and_model() -> None:
    """Передаёт марку и модель через текстовый запрос, сохраняя спецсимволы."""
    url = build_search_url(CarSearchFilters(brand="BMW", model="X5"))
    assert urlsplit(url).path == "/rossiya/avtomobili"
    assert parse_qs(urlsplit(url).query) == {"q": ["BMW X5"]}


def test_listing_url_drops_tracking_and_validates_host() -> None:
    """Сохраняет только ссылку на автомобиль Avito без параметров слежения."""
    assert validate_listing_url("/moskva/avtomobili/bmw_x5_123456789?context=x") == (
        "https://www.avito.ru/moskva/avtomobili/bmw_x5_123456789"
    )
    with pytest.raises(InvalidListing):
        validate_listing_url("https://example.com/moskva/avtomobili/bmw_x5_123456789")
